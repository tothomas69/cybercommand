"""Never present stale or partial data as 'all running' (11-21: arrstack stopped)."""

from cybernet import snapshot
from cybernet.collectors.portainer import normalize


def snap(stacks, up, total, issues=()):
	return {
		"stacks": stacks,
		"services": {"up": up, "total": total},
		"renovate": {"pending": 0, "majors": 0},
		"requests": {"pending": 0},
		"bees": [],
		"infra_issues": list(issues),
	}


ARR = [
	{"name": "arrstack", "stack": "arrstack", "state": "UNREACHABLE"},
	{"name": "cadvisor@arrstack", "stack": "cadvisor", "state": "UNREACHABLE"},
	{"name": "gitea", "stack": "gitea", "state": "ONLINE"},
]


def test_spoken_status_names_unreachable_and_counts():
	text = snapshot.status_sentence(
		snap(ARR, 13, 23, [{"level": "alert", "message": "x"}, {"level": "warn", "message": "y"}])
	)
	assert text.startswith("Arrstack is unreachable, cadvisor is unreachable; 13 of 23 services")
	assert "1 homelab alert open" in text and "all 23" not in text


def test_status_line_never_says_all_running_when_some_arent():
	line = snapshot._status_line(snap([{"name": "a", "stack": "a", "state": "ONLINE"}], 13, 23))
	assert line.startswith("13 of 23 services are running")
	assert snapshot._status_line(snap(ARR, 13, 23)).startswith("Arrstack is unreachable")
	fine = snapshot._status_line(snap([{"name": "a", "stack": "a", "state": "ONLINE"}], 5, 5))
	assert fine.startswith("All 5 services across one stack are running normally")


def test_unreachable_containers_carry_no_current_status():
	c = {
		"Id": "v",
		"Names": ["/cybercommand-voice"],
		"State": "running",
		"Status": "Up 2 hours",
		"Labels": {"com.docker.compose.project": "arrstack"},
	}
	data = normalize([{"Id": 1, "Name": "arrstack", "Status": 2}], [], {1: [c]}, [], {1})
	item = data["stacks"][0]["containers"][0]
	assert item["health"] == "unknown" and "Up" not in item["status"]
	assert item["last_status"] == "Up 2 hours"


def test_stale_media_issues_are_not_current(app):
	app.store.put("media_issues", [{"app": "Radarr", "message": "Missing root folder"}])
	app.store.source_ok("media", {})
	assert snapshot.media_fresh(app)
	app.store.source_error("media", "ConnectError")
	assert not snapshot.media_fresh(app)
	mood, reasons = snapshot.compute_mood(app, [], [], 0, [])
	assert not any("Missing root folder" in r for r in reasons)
