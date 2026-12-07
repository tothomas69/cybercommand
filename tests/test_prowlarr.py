from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from cybernet.collectors.prowlarr import ProwlarrClient, ProwlarrCollector

from .conftest import set_cfg

BASE = "http://prowlarr:9696/api/v1"


def _iso(dt: datetime) -> str:
	return dt.isoformat().replace("+00:00", "Z")


def mock_prowlarr(until: datetime | None = None) -> None:
	now = datetime.now(UTC)
	respx.get(f"{BASE}/system/status").mock(
		return_value=httpx.Response(200, json={"version": "2.1.5"})
	)
	respx.get(f"{BASE}/indexer").mock(
		return_value=httpx.Response(
			200,
			json=[
				{"id": 1, "name": "NZBgeek", "enable": True, "protocol": "usenet", "priority": 25},
				{"id": 2, "name": "DrunkenSlug", "enable": True, "protocol": "usenet"},
				{"id": 3, "name": "OldTracker", "enable": False, "protocol": "torrent"},
			],
		)
	)
	respx.get(f"{BASE}/indexerstatus").mock(
		return_value=httpx.Response(
			200,
			json=[
				{
					"indexerId": 1,
					"disabledTill": _iso(until or now + timedelta(hours=2)),
					"mostRecentFailure": _iso(now - timedelta(minutes=5)),
				},
				# An old failure that has since recovered.
				{"indexerId": 2, "mostRecentFailure": _iso(now - timedelta(days=3))},
			],
		)
	)
	respx.get(f"{BASE}/indexerstats").mock(
		return_value=httpx.Response(
			200,
			json={
				"indexers": [
					{
						"indexerId": 1,
						"numberOfQueries": 100,
						"numberOfRssQueries": 20,
						"numberOfGrabs": 7,
						"numberOfFailedQueries": 4,
						"averageResponseTime": 812,
					},
					{"indexerId": 2, "numberOfQueries": 1300, "numberOfGrabs": 40},
				]
			},
		)
	)
	respx.get(f"{BASE}/health").mock(
		return_value=httpx.Response(
			200,
			json=[
				{
					"source": "IndexerStatusCheck",
					"type": "warning",
					"message": "Indexers unavailable due to failures: NZBgeek",
				}
			],
		)
	)
	respx.get(f"{BASE}/applications").mock(
		return_value=httpx.Response(
			200,
			json=[
				{"name": "Sonarr", "implementation": "Sonarr", "syncLevel": "fullSync"},
				{"name": "Radarr", "implementation": "Radarr", "syncLevel": "fullSync"},
			],
		)
	)


@pytest.fixture
def prowlarr_live(app):
	set_cfg(app, "general", demo_mode=False)
	app.vault.set("prowlarr_api_key", "px", actor="test")
	from cybernet.gateway import Gateway

	return Gateway(app)


@respx.mock
async def test_collector_states_and_footer(prowlarr_live, app):
	from cybernet.snapshot import build

	mock_prowlarr()
	data = await ProwlarrCollector(app).collect()
	states = {i["name"]: i["state"] for i in data["indexers"]}
	assert states == {"NZBgeek": "backing_off", "DrunkenSlug": "ok", "OldTracker": "disabled"}
	assert data["indexers"][0]["name"] == "NZBgeek"  # problems sort first
	assert data["counts"] == {"total": 3, "enabled": 2, "ok": 1, "problems": 1}
	assert data["totals"] == {"queries": 1420, "grabs": 47, "days": 7}
	assert [a["name"] for a in data["apps"]] == ["Sonarr", "Radarr"]
	assert respx.calls[0].request.headers["x-api-key"] == "px"

	app.store.source_ok("prowlarr", data)
	snap = build(app)
	assert snap["prowlarr"]["problems"][0]["name"] == "NZBgeek"
	trouble = next(line for line in snap["ticker"] if line.startswith("Prowlarr has"))
	assert trouble.startswith("Prowlarr has one of two indexers in trouble: NZBgeek is backing off")
	assert "Prowlarr warns: Indexers unavailable due to failures: NZBgeek" in snap["ticker"]


@respx.mock
async def test_footer_when_all_healthy(prowlarr_live, app):
	from cybernet.snapshot import build

	mock_prowlarr(until=datetime.now(UTC) - timedelta(hours=1))
	respx.get(f"{BASE}/indexerstatus").mock(return_value=httpx.Response(200, json=[]))
	respx.get(f"{BASE}/health").mock(return_value=httpx.Response(200, json=[]))
	app.store.source_ok("prowlarr", await ProwlarrCollector(app).collect())
	assert (
		"Both Prowlarr indexers are healthy; this week they answered 1,420 searches and sent 47 grabs."
		in build(app)["ticker"]
	)


@respx.mock
async def test_search_sorts_by_availability():
	route = respx.get(f"{BASE}/search").mock(
		return_value=httpx.Response(
			200,
			json=[
				{"title": "Show.S01.720p", "indexer": "A", "size": 2e9, "seeders": 3, "age": 10},
				{
					"title": "Show.S01.1080p",
					"indexer": "B",
					"size": 5e9,
					"grabs": 250,
					"categories": [{"name": "TV/HD"}],
				},
			],
		)
	)
	client = ProwlarrClient("http://prowlarr:9696", "px")
	rows = await client.search("Show", "tv")
	await client.close()
	assert [r["title"] for r in rows] == ["Show.S01.1080p", "Show.S01.720p"]
	assert rows[0]["size_gb"] == 5.0 and rows[0]["category"] == "TV/HD"
	assert route.calls[0].request.url.params["categories"] == "5000"


@respx.mock
async def test_gateway_test_indexers(prowlarr_live, app):
	respx.post(f"{BASE}/indexer/testall").mock(
		return_value=httpx.Response(
			400,
			json=[
				{"id": 1, "isValid": False, "validationFailures": [{"errorMessage": "API limit"}]},
				{"id": 2, "isValid": True, "validationFailures": []},
			],
		)
	)
	respx.get(f"{BASE}/indexer").mock(
		return_value=httpx.Response(
			200, json=[{"id": 1, "name": "NZBgeek"}, {"id": 2, "name": "DrunkenSlug"}]
		)
	)
	res = await prowlarr_live.call("chief", "test_indexers", {}, "indexers backing off")
	assert res.status == "executed"
	assert res.message == "1 of 2 indexers passed; failed: NZBgeek"
	assert res.data["failed"] == [{"name": "NZBgeek", "error": "API limit"}]


async def test_gateway_test_indexers_limits(prowlarr_live, app):
	set_cfg(app, "prowlarr", test_daily_limit=0)
	res = await prowlarr_live.call("chief", "test_indexers", {})
	assert res.status == "denied" and "limit" in res.message
	set_cfg(app, "gateway", prowlarr_mode="propose")
	set_cfg(app, "prowlarr", test_daily_limit=6)
	res = await prowlarr_live.call("chief", "test_indexers", {})
	assert res.status == "proposed"
