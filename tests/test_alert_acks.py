"""Acknowledging an alert: quiet (card, badge, orb, heartbeat) until it clears, then
the next time it happens it alerts again."""

from cybernet import alertacks, snapshot
from cybernet.collectors.media import MEDIA_ISSUES_KEY, MediaCollector
from cybernet.heartbeat import open_alerts

from .conftest import set_cfg
from .test_api import client, login  # noqa: F401 - fixture
from .test_media_watch import NZB_OK, arr

INDEXER = {
	"type": "warning",
	"source": "IndexerStatusCheck",
	"message": "Indexers unavailable due to failures: NZBFinder (Prowlarr)",
}
AID = "media:tv:health:IndexerStatusCheck"


async def confirm_indexer_alert(app):
	# One poll confirms it, here and once the indexer backoff threshold (PR #35) lands.
	set_cfg(app, "media", watch_polls=1, backoff_alert_minutes=5, interval_seconds=300)
	c = MediaCollector(app)
	await c.after({"tv": arr([INDEXER]), "nzbget": NZB_OK})
	return c


async def test_ack_quiets_the_alert_and_closes_its_notice(app):
	await confirm_indexer_alert(app)
	rid = app.store.add_request("media", "Sonarr: needs you", {"text": "x"}, None, dedupe=AID)
	[a] = snapshot.active_alerts(app)
	assert a["id"] == AID
	assert snapshot.build(app)["mood"] == "alert"

	alertacks.acknowledge(app, AID, a["message"])

	assert snapshot.active_alerts(app) == []
	assert [x["id"] for x in snapshot.active_alerts(app, acked=True)] == [AID]
	snap = snapshot.build(app)
	assert snap["mood"] != "alert" and snap["requests"]["pending"] == 0
	assert app.store.pending_request_ids(AID) == [] and rid
	assert app.store.audit_rows(limit=5)[0]["action"] == "alert_acknowledged"


async def test_ack_is_dropped_when_the_issue_clears_so_a_repeat_alerts(app):
	c = await confirm_indexer_alert(app)
	alertacks.acknowledge(app, AID, "x")
	await c.after({"tv": arr([INDEXER]), "nzbget": NZB_OK})  # still there: still quiet
	assert snapshot.active_alerts(app) == []
	await c.after({"tv": arr(), "nzbget": NZB_OK})  # cleared: the ack goes with it
	assert alertacks.acks(app) == {} and app.store.get(MEDIA_ISSUES_KEY) == []
	await c.after({"tv": arr([INDEXER]), "nzbget": NZB_OK})  # back again
	assert [a["id"] for a in snapshot.active_alerts(app)] == [AID]


def test_acked_infra_alert_stops_failing_the_heartbeat(app):
	app.store.put(
		"infra_issues",
		[{"key": "raid:NAS:md4", "level": "alert", "source": "storage", "message": "md4 degraded"}],
	)
	assert open_alerts(app) == ["md4 degraded"]
	alertacks.acknowledge(app, "infra:raid:NAS:md4", "md4 degraded")
	assert open_alerts(app) == [] and snapshot.active_alerts(app) == []
	assert alertacks.unacknowledge(app, "infra:raid:NAS:md4")
	assert open_alerts(app) == ["md4 degraded"]


def test_ack_route_only_takes_open_alerts(client):  # noqa: F811
	app = client.services.app
	assert client.post("/api/alerts/ack", json={"id": "infra:x"}).status_code == 401
	login(client)
	assert client.post("/api/alerts/ack", json={"id": "infra:nope"}).status_code == 404
	app.store.put(
		"infra_issues",
		[{"key": "raid:NAS:md4", "level": "alert", "source": "storage", "message": "md4 degraded"}],
	)
	assert client.post("/api/alerts/ack", json={"id": "infra:raid:NAS:md4"}).json()["ok"]
	assert "infra:raid:NAS:md4" in alertacks.acks(app)
	assert client.post("/api/alerts/unack", json={"id": "infra:raid:NAS:md4"}).json()["ok"]
	assert alertacks.acks(app) == {}


async def test_acking_does_not_make_the_orb_busy(app):
	await confirm_indexer_alert(app)
	alertacks.acknowledge(app, AID, "x")
	assert snapshot.build(app)["mood"] == "calm"
