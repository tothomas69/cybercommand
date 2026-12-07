import httpx
import pytest
import respx

from cybernet.collectors.devices import DevicesCollector, NodeExporterReader, parse_prometheus_text
from cybernet.collectors.media import ArrClient

from .conftest import set_cfg

SCRAPE_1 = """# HELP node_cpu_seconds_total x
node_cpu_seconds_total{cpu="0",mode="idle"} 900
node_cpu_seconds_total{cpu="0",mode="user"} 100
node_memory_MemTotal_bytes 8e9
node_memory_MemAvailable_bytes 2e9
node_filesystem_size_bytes{device="/dev/md0",fstype="ext4",mountpoint="/mnt/md0"} 8e12
node_filesystem_avail_bytes{device="/dev/md0",fstype="ext4",mountpoint="/mnt/md0"} 2e12
node_filesystem_size_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 1e10
node_filesystem_avail_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 5e9
node_filesystem_size_bytes{device="tmpfs",fstype="tmpfs",mountpoint="/run"} 9e13
node_network_receive_bytes_total{device="eth0"} 1000
node_network_transmit_bytes_total{device="eth0"} 1000
node_network_receive_bytes_total{device="lo"} 999999
"""
SCRAPE_2 = SCRAPE_1.replace('mode="idle"} 900', 'mode="idle"} 950').replace(
	'mode="user"} 100', 'mode="user"} 150'
)


def test_parse_prometheus_text():
	samples = parse_prometheus_text(SCRAPE_1)
	assert ("node_memory_MemTotal_bytes", {}, 8e9) in samples
	assert any(labels.get("mountpoint") == "/mnt/md0" for _, labels, _ in samples)


def test_node_exporter_reader_rates_and_storage():
	r = NodeExporterReader()
	first = r.read(SCRAPE_1, "", 1000)
	assert first["cpu"] is None  # needs two scrapes for a rate
	assert first["memory"] == 75
	assert (
		first["storage"] == 75 and first["storage_detail"]["mount"] == "/mnt/md0"
	)  # largest real fs, tmpfs ignored
	second = r.read(SCRAPE_2, "", 1000)
	assert second["cpu"] == 50  # 50 busy of 100 cpu-seconds
	assert r.read(SCRAPE_2, "/", 1000)["storage"] == 50  # explicit mount


def test_node_exporter_reader_directional_traffic(monkeypatch):
	"""The NAS reports in and out separately (for the orb's network ring)."""
	import cybernet.collectors.devices as devices

	clock = iter([100.0, 110.0, 120.0])
	monkeypatch.setattr(devices.time, "monotonic", lambda: next(clock))
	r = NodeExporterReader()
	first = r.read(SCRAPE_1, "", 1000)
	assert first["net_in_bps"] is None and first["net_out_bps"] is None  # needs two scrapes
	# +12.5 MB received and +1.25 MB sent on eth0 over 10 s; lo is ignored
	busy = SCRAPE_1.replace(
		'receive_bytes_total{device="eth0"} 1000', 'receive_bytes_total{device="eth0"} 12501000'
	).replace(
		'transmit_bytes_total{device="eth0"} 1000', 'transmit_bytes_total{device="eth0"} 1251000'
	)
	second = r.read(busy, "", 1000)
	assert (second["net_in_bps"], second["net_out_bps"]) == (10_000_000, 1_000_000)
	assert (second["net_in_pct"], second["net_out_pct"], second["network"]) == (1, 0, 1)
	# A counter reset (NAS reboot) reads as zero traffic, never negative
	third = r.read(SCRAPE_1, "", 1000)
	assert (third["net_in_bps"], third["net_out_bps"]) == (0, 0)


@respx.mock
async def test_proxmox_and_node_exporter_sides(app):
	set_cfg(
		app,
		"devices",
		left={
			"label": "PVE",
			"kind": "proxmox",
			"url": "https://pve:8006",
			"proxmox_token_id": "cybernet@pve!hud",
			"top_metric": "cpu",
			"bottom_metric": "memory",
		},
		right={
			"label": "NAS",
			"kind": "node_exporter",
			"url": "http://nas:9100/metrics",
			"top_metric": "cpu",
			"bottom_metric": "storage",
		},
	)
	app.vault.set("proxmox_token_secret", "s3cret", actor="test")
	nodes = respx.get("https://pve:8006/api2/json/nodes").mock(
		return_value=httpx.Response(
			200,
			json={
				"data": [
					{
						"node": "pve",
						"cpu": 0.123,
						"mem": 31e9,
						"maxmem": 62e9,
						"disk": 1,
						"maxdisk": 2,
						"uptime": 99,
					}
				]
			},
		)
	)
	respx.get("https://pve:8006/api2/json/nodes/pve/storage").mock(
		return_value=httpx.Response(
			200,
			json={
				"data": [
					{
						"storage": "local-lvm",
						"used": 600e9,
						"total": 1000e9,
						"active": 1,
						"enabled": 1,
					}
				]
			},
		)
	)
	respx.get("https://pve:8006/api2/json/nodes/pve/lxc").mock(
		return_value=httpx.Response(
			200,
			json={
				"data": [
					{
						"vmid": 107,
						"name": "core",
						"status": "running",
						"cpu": 0.05,
						"mem": 1,
						"maxmem": 4,
						"disk": 2e9,
						"maxdisk": 8e9,
						"uptime": 3600,
					}
				]
			},
		)
	)
	respx.get("https://pve:8006/api2/json/nodes/pve/qemu").mock(
		return_value=httpx.Response(200, json={"data": []})
	)
	respx.get("https://pve:8006/api2/json/nodes/pve/rrddata").mock(
		return_value=httpx.Response(200, json={"data": [{"netin": 1.25e6, "netout": 1.25e6}]})
	)
	respx.get("http://nas:9100/metrics").mock(return_value=httpx.Response(200, text=SCRAPE_1))
	data = await DevicesCollector(app).collect()
	left, right = data["left"], data["right"]
	assert left["ok"] and (left["cpu"], left["memory"], left["storage"], left["network"]) == (
		12,
		50,
		60,
		2,
	)
	assert left["guests"][0]["name"] == "core"
	# New: LXC disk, every storage pool, and directional traffic in bits/second.
	assert left["guests"][0]["disk_pct"] == 25 and left["guests"][0]["uptime_s"] == 3600
	assert left["storages"][0]["used_pct"] == 60 and left["storages"][0]["size_gb"] == 1000
	assert (left["net_in_bps"], left["net_out_bps"]) == (10_000_000, 10_000_000)
	assert (left["net_in_pct"], left["net_out_pct"]) == (1, 1)
	assert "PVEAPIToken=cybernet@pve!hud=s3cret" in nodes.calls[0].request.headers["authorization"]
	assert right["ok"] and right["storage"] == 75 and right["label"] == "NAS"


@respx.mock
async def test_one_side_failing_keeps_the_other(app):
	set_cfg(
		app,
		"devices",
		left={"label": "PVE", "kind": "proxmox", "url": "https://pve:8006"},
		right={"label": "NAS", "kind": "node_exporter", "url": "http://nas:9100/metrics"},
	)
	respx.get("http://nas:9100/metrics").mock(return_value=httpx.Response(200, text=SCRAPE_1))
	data = await DevicesCollector(app).collect()
	assert data["left"]["ok"] is False and "token" in data["left"]["error"]
	assert data["right"]["ok"] is True


@respx.mock
async def test_arr_lookup_and_add():
	client = ArrClient("movie", "http://radarr:7878", "key")
	respx.get("http://radarr:7878/api/v3/movie/lookup").mock(
		return_value=httpx.Response(
			200,
			json=[
				{
					"title": "Dune",
					"year": 2021,
					"tmdbId": 438631,
					"overview": "Paul...",
					"studio": "Legendary",
				},
				{"title": "Dune", "year": 1984, "tmdbId": 841, "id": 12},
			],
		)
	)
	results = await client.lookup("dune")
	assert results[0] == {
		"kind": "movie",
		"title": "Dune",
		"year": 2021,
		"id": 438631,
		"in_library": False,
		"overview": "Paul...",
		"network": "Legendary",
		"seasons": None,
	}
	assert results[1]["in_library"] is True
	add = respx.post("http://radarr:7878/api/v3/movie").mock(
		return_value=httpx.Response(201, json={"id": 50})
	)
	await client.add({"title": "Dune", "tmdbId": 438631}, 4, "/movies", True)
	import json

	body = json.loads(add.calls[0].request.content)
	assert body["qualityProfileId"] == 4 and body["rootFolderPath"] == "/movies"
	assert body["addOptions"] == {"searchForMovie": True} and body["monitored"] is True
	assert add.calls[0].request.headers["x-api-key"] == "key"
	await client.close()


@pytest.fixture
def media_live(app):
	set_cfg(app, "general", demo_mode=False)
	app.vault.set("radarr_api_key", "key", actor="test")
	from cybernet.gateway import Gateway

	return Gateway(app)


@respx.mock
async def test_gateway_add_media(media_live, app):
	respx.get("http://radarr:7878/api/v3/movie/lookup").mock(
		side_effect=lambda req: httpx.Response(
			200,
			json=[{"title": "Dune", "year": 2021, "tmdbId": 438631}]
			if "438631" in str(req.url)
			else [{"title": "Alien", "year": 1979, "tmdbId": 348, "id": 3}],
		)
	)
	respx.get("http://radarr:7878/api/v3/qualityprofile").mock(
		return_value=httpx.Response(200, json=[{"id": 4, "name": "HD"}])
	)
	respx.get("http://radarr:7878/api/v3/rootfolder").mock(
		return_value=httpx.Response(200, json=[{"path": "/movies"}])
	)
	respx.get("http://radarr:7878/api/v3/movie").mock(
		return_value=httpx.Response(
			200, json=[{"qualityProfileId": 4, "path": "/movies/Alien (1979)"}]
		)
	)
	respx.post("http://radarr:7878/api/v3/movie").mock(
		return_value=httpx.Response(201, json={"id": 51})
	)
	res = await media_live.call(
		"chief",
		"add_media",
		{"kind": "movie", "id": 438631, "title": "Dune (2021)"},
		"asked by voice",
	)
	assert res.status == "executed" and "Dune (2021)" in res.message and "Radarr" in res.message
	dup = await media_live.call(
		"chief", "add_media", {"kind": "movie", "id": 348, "title": "Alien"}
	)
	assert dup.status == "denied" and "already in the library" in dup.message


async def test_gateway_add_media_daily_limit(media_live, app):
	set_cfg(app, "media", add_daily_limit=0)
	res = await media_live.call("chief", "add_media", {"kind": "tv", "id": 1, "title": "x"})
	assert res.status == "denied" and "limit" in res.message


@respx.mock
async def test_defaults_follow_the_existing_library():
	client = ArrClient("tv", "http://sonarr:8989", "key")
	respx.get("http://sonarr:8989/api/v3/qualityprofile").mock(
		return_value=httpx.Response(
			200, json=[{"id": 1, "name": "Any"}, {"id": 6, "name": "HD-1080p"}]
		)
	)
	respx.get("http://sonarr:8989/api/v3/rootfolder").mock(
		return_value=httpx.Response(200, json=[{"path": "/tv/kids"}, {"path": "/tv/main"}])
	)
	respx.get("http://sonarr:8989/api/v3/series").mock(
		return_value=httpx.Response(
			200,
			json=[
				{"qualityProfileId": 6, "path": "/tv/main/Severance"},
				{"qualityProfileId": 6, "path": "/tv/main/Andor"},
				{"qualityProfileId": 1, "path": "/tv/kids/Bluey"},
			],
		)
	)
	assert await client.defaults("", "") == (6, "/tv/main")
	assert await client.defaults("Any", "/tv/kids") == (
		1,
		"/tv/kids",
	)  # explicit settings still win
	await client.close()


@respx.mock
async def test_recent_imports_grouped_with_posters():
	client = ArrClient("tv", "http://sonarr:8989", "key")
	series = {
		"title": "Miracle Workers",
		"images": [{"coverType": "poster", "remoteUrl": "https://artworks.thetvdb.com/p.jpg"}],
	}
	q = {"quality": {"name": "WEBDL-1080p"}}
	respx.get("http://sonarr:8989/api/v3/history").mock(
		return_value=httpx.Response(
			200,
			json={
				"records": [
					{
						"date": "2026-11-01T01:38:29Z",
						"series": series,
						"episode": {"seasonNumber": 1, "episodeNumber": 7, "title": "1 Hour"},
						"quality": q,
					},
					{
						"date": "2026-11-01T01:38:25Z",
						"series": series,
						"episode": {"seasonNumber": 1, "episodeNumber": 6, "title": "1 Day"},
						"quality": q,
					},
					{
						"date": "2026-11-01T01:38:24Z",
						"series": series,
						"episode": {"seasonNumber": 1, "episodeNumber": 4, "title": "6 Days"},
						"quality": q,
					},
					{
						"date": "2026-10-30T10:00:00Z",
						"series": {"title": "Andor", "images": []},
						"episode": {"seasonNumber": 2, "episodeNumber": 3, "title": "Harvest"},
						"quality": q,
					},
				]
			},
		)
	)
	recent = await client.recent()
	assert (
		recent[0]["title"] == "Miracle Workers" and recent[0]["detail"] == "S01E04–E07 · 3 episodes"
	)
	assert recent[0]["poster"].endswith("p.jpg") and recent[0]["quality"] == "WEBDL-1080p"
	assert recent[1]["detail"] == "S02E03 · Harvest" and recent[1]["poster"] is None
	await client.close()

	movies = ArrClient("movie", "http://radarr:7878", "key")
	respx.get("http://radarr:7878/api/v3/history").mock(
		return_value=httpx.Response(
			200,
			json={
				"records": [
					{
						"date": "2026-10-24T03:01:35Z",
						"movie": {
							"title": "Just Play Dead",
							"year": 2026,
							"images": [
								{
									"coverType": "poster",
									"remoteUrl": "https://image.tmdb.org/t/p/original/x.jpg",
								}
							],
						},
						"quality": {"quality": {"name": "WEBDL-2160p"}},
					}
				]
			},
		)
	)
	m = (await movies.recent())[0]
	assert m["detail"] == "2026" and m["poster"] == "https://image.tmdb.org/t/p/w342/x.jpg"
	await movies.close()


def test_pinned_containers_order_and_missing():
	from cybernet.snapshot import _containers

	rows = [
		{"name": "plex", "host": "arrstack", "cpu": 50.0, "mem_mb": 300},
		{"name": "grafana", "host": "core", "cpu": 1.0, "mem_mb": 300},
	]
	assert _containers(rows, []) == rows
	pinned = _containers(rows, ["grafana@core", "gone@nas", "plex@arrstack"])
	assert [c["name"] for c in pinned] == ["grafana", "gone", "plex"] and pinned[1][
		"missing"
	] is True


def test_old_container_query_is_upgraded(tmp_path):
	from cybernet.config import OLD_TOP_CONTAINERS_QUERY, ConfigManager, RuntimeConfig
	from cybernet.store import Store

	st = Store(tmp_path / "c.db")
	cfg = RuntimeConfig().model_dump(mode="json")
	cfg["prometheus"]["top_containers_cpu_query"] = OLD_TOP_CONTAINERS_QUERY
	st.put("config", cfg)
	cm = ConfigManager(st)
	assert not cm.config.prometheus.top_containers_cpu_query.startswith("topk")
	assert not st.get("config")["prometheus"]["top_containers_cpu_query"].startswith("topk")
	st.close()


@respx.mock
async def test_interleaved_episodes_still_grouped():
	client = ArrClient("tv", "http://sonarr:8989", "key")
	vq, bm, q = (
		{"title": "VisionQuest", "images": []},
		{"title": "Best Medicine", "images": []},
		{"quality": {"name": "x"}},
	)
	respx.get("http://sonarr:8989/api/v3/history").mock(
		return_value=httpx.Response(
			200,
			json={
				"records": [
					{
						"date": "3",
						"series": vq,
						"episode": {"seasonNumber": 1, "episodeNumber": 6},
						"quality": q,
					},
					{
						"date": "2",
						"series": bm,
						"episode": {"seasonNumber": 2, "episodeNumber": 5},
						"quality": q,
					},
					{
						"date": "1",
						"series": vq,
						"episode": {"seasonNumber": 1, "episodeNumber": 3},
						"quality": q,
					},
				]
			},
		)
	)
	recent = await client.recent()
	assert [r["title"] for r in recent] == ["VisionQuest", "Best Medicine"]
	assert recent[0]["detail"] == "S01E03–E06 · 2 episodes"
	await client.close()


def test_reimported_episode_counts_once():
	import asyncio

	async def run():
		with respx.mock:
			client = ArrClient("tv", "http://sonarr:8989", "key")
			vq, q = {"title": "VisionQuest", "images": []}, {"quality": {"name": "x"}}
			respx.get("http://sonarr:8989/api/v3/history").mock(
				return_value=httpx.Response(
					200,
					json={
						"records": [
							{
								"date": "3",
								"series": vq,
								"episode": {"seasonNumber": 1, "episodeNumber": 4},
								"quality": q,
							},
							{
								"date": "2",
								"series": vq,
								"episode": {"seasonNumber": 1, "episodeNumber": 4},
								"quality": q,
							},
							{
								"date": "1",
								"series": vq,
								"episode": {"seasonNumber": 1, "episodeNumber": 3},
								"quality": q,
							},
						]
					},
				)
			)
			recent = await client.recent()
			await client.close()
			return recent

	assert asyncio.run(run())[0]["detail"] == "S01E03–E04 · 2 episodes"


SESSIONS = [
	{
		"UserName": "Alex",
		"DeviceName": "Living Room TV",
		"Client": "Jellyfin Android TV",
		"NowPlayingItem": {
			"Type": "Episode",
			"SeriesName": "Miracle Workers",
			"Name": "1 Hour",
			"ParentIndexNumber": 1,
			"IndexNumber": 7,
			"RunTimeTicks": 1800 * 10_000_000,
			"Id": "e1",
			"SeriesId": "aa11bb22cc33",
		},
		"PlayState": {
			"PositionTicks": 900 * 10_000_000,
			"IsPaused": False,
			"PlayMethod": "Transcode",
		},
	},
	{
		"UserName": "Kid",
		"DeviceName": "iPad",
		"NowPlayingItem": {
			"Type": "Movie",
			"Name": "Dune",
			"ProductionYear": 2021,
			"RunTimeTicks": 0,
			"Id": "dd44ee55ff66",
		},
		"PlayState": {"IsPaused": True, "PlayMethod": "DirectPlay"},
	},
	{"UserName": "Idle", "DeviceName": "Phone"},
]


def test_jellyfin_now_playing():
	from cybernet.collectors.jellyfin import now_playing

	np = now_playing(SESSIONS)
	assert len(np) == 2  # idle sessions are skipped
	assert np[0] == {
		"user": "Alex",
		"title": "Miracle Workers",
		"detail": "S01E07 · 1 Hour",
		"kind": "Episode",
		"pct": 50,
		"left_min": 15,
		"paused": False,
		"device": "Living Room TV",
		"client": "Jellyfin Android TV",
		"transcoding": True,
		"poster_id": "aa11bb22cc33",
	}
	assert np[1]["detail"] == "2021" and np[1]["paused"] is True and np[1]["pct"] is None


@respx.mock
async def test_jellyfin_collector_and_footer(app):
	from cybernet.collectors.jellyfin import JellyfinCollector
	from cybernet.snapshot import build

	app.vault.set("jellyfin_api_key", "jf", actor="test")
	base = "http://jellyfin:8096"
	info = respx.get(f"{base}/System/Info").mock(
		return_value=httpx.Response(200, json={"ServerName": "Draconis", "Version": "12.2.0"})
	)
	respx.get(f"{base}/Sessions").mock(return_value=httpx.Response(200, json=SESSIONS))
	respx.get(f"{base}/Items/Counts").mock(
		return_value=httpx.Response(
			200, json={"MovieCount": 120, "SeriesCount": 45, "EpisodeCount": 2100}
		)
	)
	data = await JellyfinCollector(app).collect()
	assert data["server"] == "Draconis" and data["counts"] == {
		"movies": 120,
		"series": 45,
		"episodes": 2100,
	}
	assert info.calls[0].request.headers["authorization"] == 'MediaBrowser Token="jf"'
	app.store.source_ok("jellyfin", data)
	lines = build(app)["ticker"]
	assert (
		"On Jellyfin, Alex is watching Miracle Workers S01E07 · 1 Hour on Living Room TV, 50% through "
		"with about 15 minutes to go. It's transcoding."
	) in lines
