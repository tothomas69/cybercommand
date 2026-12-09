"""Console Alerts card: every orb-amber alert with its app, full text and a config link."""

from cybernet import snapshot

from .conftest import set_cfg


def test_radarr_health_alert_names_radarr_and_links_it(app):
	set_cfg(app, "media", radarr_url="http://radarr:7878")
	msg = "Radarr: Missing root folder for movie collection: /mnt/nas/incoming/movies"
	app.store.put(
		"media_issues",
		[
			{
				"key": "movie:health:RootFolderCheck",
				"app": "Radarr",
				"message": msg,
				"fixable": False,
				"todo": "Fix the path in Radarr",
			}
		],
	)
	[a] = snapshot.active_alerts(app)
	assert a["app"] == "Radarr" and a["message"] == msg  # whole text, not cut at 120
	assert a["todo"] == "Fix the path in Radarr"
	assert a["link"] == {"label": "Open Radarr", "url": "http://radarr:7878"}


def test_login_notices_and_warnings_stay_off_the_card(app):
	app.store.put(
		"media_issues", [{"key": "tv:login", "app": "Sonarr", "message": "x", "alert": False}]
	)
	app.store.put(
		"infra_issues",
		[{"key": "stopped:arr", "level": "warn", "source": "portainer", "message": "y"}],
	)
	assert snapshot.active_alerts(app) == []


def test_infra_alert_links_its_app_and_unlinked_sources_still_show(app):
	app.store.put(
		"infra_issues",
		[
			{
				"key": "guest:pve:106",
				"level": "alert",
				"source": "proxmox",
				"message": "arrstack stopped",
			},
			{
				"key": "raid:NAS:md4",
				"level": "alert",
				"source": "storage",
				"message": "md4 degraded",
			},
		],
	)
	px, nas = snapshot.active_alerts(app)
	assert px["app"] == "Proxmox" and px["link"]["label"] == "Open Proxmox"
	assert nas["app"] == "NAS" and nas["link"] is None


def test_snapshot_carries_alerts(app):
	assert "alerts" in snapshot.build(app)


def test_indexer_alert_jumps_to_the_prowlarr_card(app):
	app.store.put(
		"media_issues",
		[
			{
				"key": "tv:health:IndexerStatusCheck",
				"app": "Sonarr",
				"message": "Sonarr: Indexers unavailable due to failures: NZBFinder (Prowlarr)",
				"fixable": False,
			},
			{
				"key": "movie:health:RootFolderCheck",
				"app": "Radarr",
				"message": "Radarr: Missing root folder",
				"fixable": False,
			},
		],
	)
	indexer, root = snapshot.active_alerts(app)
	assert indexer["goto"] == {"page": "sources", "card": "prowlarr"}
	assert root["goto"] is None  # fixed in Radarr itself: the Open Radarr button covers it
