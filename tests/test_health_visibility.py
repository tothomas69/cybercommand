"""2026-11-21: pve's API timed out, arrstack's environment was down with five *arr
containers stopped, and a backup hung on dead NFS. The HUD said calm and the report
said "no infra issues". Each of those must now be an infra issue."""

import time

from cybernet.collectors import health
from cybernet.collectors.portainer import normalize, stack_state

from .conftest import set_cfg

NOW = 1_800_000_000.0
GRACE = 180


def run(devices=None, portainer=None, sources=None, fail_since=None, now=NOW):
	fs = {} if fail_since is None else fail_since
	return health.platform_issues(devices, portainer, sources or {}, fs, GRACE, now), fs


# ---------------------------------------------------------------- devices


def test_api_timeout_is_an_alert_after_the_grace_not_before():
	dev = {"left": {"label": "PVE", "kind": "proxmox", "ok": False, "error": "ReadTimeout: "}}
	issues, fs = run(devices=dev)
	assert issues == {}  # first sighting: inside the grace
	issues, _ = run(devices=dev, fail_since=fs, now=NOW + 300)
	i = issues["device:PVE"]
	assert i["level"] == "alert" and i["hud"] == "API TIMEOUT"
	assert "reachable but its API isn't answering" in i["message"] and "5 min" in i["message"]


def test_recovery_resets_the_grace():
	bad = {"left": {"label": "PVE", "kind": "proxmox", "ok": False, "error": "ConnectError: x"}}
	_, fs = run(devices=bad)
	run(devices={"left": {"label": "PVE", "ok": True}}, fail_since=fs, now=NOW + 60)
	assert fs == {}
	issues, _ = run(devices=bad, fail_since=fs, now=NOW + 120)
	assert issues == {}  # a new failure starts a fresh grace


def test_switched_off_or_unconfigured_devices_are_not_faults():
	for err in ("off", "url not set"):
		issues, fs = run(devices={"r": {"label": "NAS", "ok": False, "error": err}}, now=NOW)
		issues, _ = run(
			devices={"r": {"label": "NAS", "ok": False, "error": err}}, fail_since=fs, now=NOW + 999
		)
		assert issues == {}


# ---------------------------------------------------------------- portainer


def c(name, state, status, project="arrstack"):
	return {
		"Id": name,
		"Names": [f"/{name}"],
		"State": state,
		"Status": status,
		"Labels": {"com.docker.compose.project": project},
	}


ENVS = [{"Id": 1, "Name": "arrstack", "Status": 1}]
ARR = [
	c("sonarr", "exited", "Exited (0) 22 hours ago"),
	c("radarr", "exited", "Exited (0) 22 hours ago"),
	c("jellyfin", "running", "Up 1 minute (healthy)"),
]


def test_stopped_services_count_and_are_a_warning_not_an_auto_restart():
	data = normalize(ENVS, [], {1: ARR}, ["arrstack"])
	st = data["stacks"][0]
	assert st["state"] == "PARTIAL"  # not DEGRADED: that would auto-restart them
	assert data["services"] == {"up": 1, "total": 3}  # stopped ones stay in the total
	issues, _ = run(portainer=data)
	i = issues["stopped:arrstack"]
	assert i["level"] == "warn" and "2 of 3 containers stopped (sonarr, radarr)" in i["message"]


def test_all_stopped_is_stopped():
	assert stack_state(["stopped", "stopped"], 1) == "STOPPED"
	assert stack_state(["stopped", "down"], 1) == "DOWN"  # a crash still wins


def test_unreachable_env_keeps_last_known_services_and_alerts():
	envs = [{"Id": 1, "Name": "arrstack", "Status": 2}]
	data = normalize(envs, [], {1: ARR}, ["arrstack"], unreachable={1})
	st = data["stacks"][0]
	assert st["state"] == "UNREACHABLE"
	assert data["services"] == {"up": 0, "total": 3}  # 23 -> 13 can't happen silently
	assert {x["health"] for x in st["containers"]} == {"unknown"}
	data["env_errors"] = {"arrstack": "Portainer reports the environment DOWN"}
	_, fs = run(portainer=data)
	issues, _ = run(portainer=data, fail_since=fs, now=NOW + 240)
	i = issues["env:arrstack"]
	assert i["level"] == "alert" and "sonarr" in i["message"] and "4 min" in i["message"]


async def test_collector_keeps_last_containers_when_an_env_goes_dark(app, monkeypatch):
	from cybernet.collectors import portainer as pm

	class Fake:
		def __init__(self, status, listed):
			self.status, self.listed = status, listed

		async def endpoints(self):
			return [{"Id": 1, "Name": "arrstack", "Status": self.status}]

		async def stacks(self):
			return []

		async def containers(self, _):
			return self.listed

		async def close(self):
			pass

	set_cfg(app, "portainer", environments=["arrstack"])
	col = pm.PortainerCollector(app)
	monkeypatch.setattr(col, "client", lambda: Fake(1, ARR))
	await col.collect()
	monkeypatch.setattr(col, "client", lambda: Fake(2, []))
	data = await col.collect()
	assert data["services"]["total"] == 3 and data["stacks"][0]["state"] == "UNREACHABLE"
	assert "arrstack" in data["env_errors"]


# ---------------------------------------------------------------- sources + backups


def test_failing_source_warns_after_grace():
	src = {"kea": {"ok": 0, "error": "ConnectError"}, "weather": {"ok": 0, "error": "x"}}
	_, fs = run(sources=src)
	issues, _ = run(sources=src, fail_since=fs, now=NOW + 600)
	assert set(issues) == {"source:kea"}  # weather is allowed to be flaky


class Cfg:
	storage_warn_pct, storage_alert_pct, disk_temp_warn_c, backup_stuck_hours = 85, 95, 55, 4


def test_hung_backup_and_unreadable_backups_are_issues():
	start = time.time() - 6 * 3600
	data = {
		"backups": {
			"PVE": [
				{"node": "pve", "guest": "106", "upid": "U", "start": start, "status": "RUNNING"}
			]
		},
		"errors": {"PVE2": "ReadTimeout: "},
	}
	issues = health.health_issues(data, None, Cfg, "America/New_York")
	stuck = issues["backup-stuck:pve:106"]
	assert stuck["level"] == "alert" and "running 6 h" in stuck["message"]
	assert issues["backup-read:PVE2"]["level"] == "warn"


def test_a_fresh_running_backup_is_fine():
	data = {
		"backups": {
			"A": [
				{"node": "n", "guest": "1", "upid": "U", "start": time.time(), "status": "RUNNING"}
			]
		}
	}
	assert health.health_issues(data, None, Cfg, "UTC") == {}
