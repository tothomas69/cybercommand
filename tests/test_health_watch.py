"""Homelab health: failed Proxmox backups, storage pools filling up, and alert email links."""

from types import SimpleNamespace

import httpx
import pytest

from cybernet.collectors import health
from cybernet.collectors.health import INFRA_ISSUES_KEY, HealthCollector, health_issues
from cybernet.gateway.gateway import WATCHDOG, Gateway
from cybernet.infrawatch import InfraWatch
from cybernet.integrations import links, mailfmt
from cybernet.snapshot import build, ticker_lines

from .conftest import set_cfg
from .test_email_report import FakeMailer

CFG = SimpleNamespace(storage_warn_pct=85, storage_alert_pct=95, disk_temp_warn_c=55)
TZ = "America/New_York"
FAILED = {
	"node": "pve",
	"guest": "",
	"upid": "UPID:pve:1:2:3:vzdump::root@pam:",
	"start": 1794358800,
	"end": 1794360000,
	"status": "job errors",
	"errors": ["ERROR: Backup of VM 107 failed - unable to open file"],
}


def devices(*pools, ok=True, label="PVE", kind="proxmox"):
	return {
		"left": {
			"ok": ok,
			"label": label,
			"kind": kind,
			"storages": [
				{"name": n, "used_pct": p, "used_gb": p * 10, "size_gb": 1000} for n, p in pools
			],
		}
	}


# ---------- what counts as an issue ----------


def test_failed_backup_is_an_alert_with_its_log_lines():
	found = health_issues({"backups": {"PVE": [FAILED]}}, None, CFG, TZ)
	(issue,) = found.values()
	assert issue["key"] == "backup:pve:job" and issue["level"] == "alert"
	assert "Proxmox backup on pve (all guests in the job) failed: job errors" in issue["message"]
	assert issue["errors"] == FAILED["errors"]


def test_backup_warnings_are_a_warning_and_ok_is_nothing():
	warned = {**FAILED, "guest": "105", "status": "WARNINGS: 2"}
	ok = {**FAILED, "guest": "106", "status": "OK"}
	found = health_issues({"backups": {"PVE": [warned, ok]}}, None, CFG, TZ)
	assert {k: v["level"] for k, v in found.items()} == {"backup:pve:105": "warn"}
	assert "finished with warnings: 2" in found["backup:pve:105"]["message"]


def test_storage_levels():
	found = health_issues({}, devices(("local", 40), ("storage2", 88), ("backup", 96)), CFG, TZ)
	assert {k: v["level"] for k, v in found.items()} == {
		"storage:PVE:storage2": "warn",
		"storage:PVE:backup": "alert",
	}
	assert found["storage:PVE:storage2"]["message"] == (
		"PVE storage storage2 is 88% full (880 of 1000 GB)"
	)


def nas(*arrays):
	return {
		"right": {
			"ok": True,
			"label": "NAS",
			"kind": "node_exporter",
			"storages": [],
			"arrays": list(arrays),
		}
	}


def md(name="md2", volume="/Volume2", state="active", active=2, required=2, failed=0):
	degraded = bool(failed) or active < required
	return {
		"name": name,
		"volume": volume,
		"state": state,
		"active": active,
		"required": required,
		"failed": failed,
		"spare": 0,
		"degraded": degraded,
	}


def test_degraded_raid_is_an_alert():
	found = health_issues({}, nas(md(active=1)), CFG, TZ)
	(issue,) = found.values()
	assert issue["key"] == "raid:NAS:md2" and issue["level"] == "alert"
	assert issue["message"] == (
		"NAS RAID /Volume2 (md2) is degraded: 1 of 2 drives active. Replace the failed drive."
	)


def test_failed_member_and_rebuild_are_named():
	found = health_issues({}, nas(md(state="recovering", active=1, failed=1)), CFG, TZ)
	msg = found["raid:NAS:md2"]["message"]
	assert "1 failed, rebuilding" in msg and found["raid:NAS:md2"]["level"] == "alert"


def test_rebuild_after_replacing_the_drive_is_only_a_warning():
	found = health_issues({}, nas(md(state="recovering")), CFG, TZ)
	assert found["raid:NAS:md2"]["level"] == "warn"
	assert found["raid:NAS:md2"]["message"] == "NAS RAID /Volume2 (md2) is rebuilding"


def test_inactive_array_is_an_alert_and_healthy_is_nothing():
	found = health_issues({}, nas(md(name="md3", volume=None, state="inactive"), md()), CFG, TZ)
	assert list(found) == ["raid:NAS:md3"] and found["raid:NAS:md3"]["level"] == "alert"


def drive(**kw):
	base = {
		"device": "sdd",
		"model": "WDC WD60EFAX",
		"serial": "WD-WX21D9876543",
		"smart_ok": True,
		"reallocated": 0,
		"pending": 0,
		"uncorrectable": 0,
		"crc_errors": 0,
		"io_errors": 0,
		"temp_c": 31,
		"link_gbps": 6.0,
		"link_max_gbps": 6.0,
	}
	return base | kw


def disk_issues(*drives):
	return health_issues({"disks": {"NAS": list(drives)}}, None, CFG, TZ)


def test_healthy_drive_is_nothing():
	assert disk_issues(drive()) == {}


def test_bay4_case_io_errors_and_slow_link_alert_even_with_smart_passed():
	(issue,) = disk_issues(drive(io_errors=7, link_gbps=3.0)).values()
	assert issue["key"] == "disk:NAS:WD-WX21D9876543" and issue["level"] == "alert"
	assert issue["message"] == (
		"NAS drive sdd (WDC WD60EFAX S/N \u2026876543): 7 read/write errors logged, "
		"link running at 3 of 6 Gb/s. Replace it."
	)


def test_failing_smart_and_bad_sectors_are_alerts():
	for kw in ({"smart_ok": False}, {"pending": 2}, {"uncorrectable": 1}):
		(issue,) = disk_issues(drive(**kw)).values()
		assert issue["level"] == "alert", kw


def test_early_signs_are_warnings():
	for kw, text in (
		({"reallocated": 8}, "8 sectors reallocated"),
		({"crc_errors": 3}, "3 link (CRC) errors: reseat it or try another bay"),
		({"link_gbps": 3.0}, "link running at 3 of 6 Gb/s"),
		({"temp_c": 57}, "57 \u00b0C"),
	):
		(issue,) = disk_issues(drive(**kw)).values()
		assert issue["level"] == "warn" and text in issue["message"], kw
		assert "Replace it" not in issue["message"]


def test_unreadable_smart_is_a_warning():
	found = health_issues({"smart_errors": {"NAS": "ConnectError: refused"}}, None, CFG, TZ)
	assert found["smart:NAS:unreachable"]["level"] == "warn"
	assert "failing drives won't be caught" in found["smart:NAS:unreachable"]["message"]


async def test_growing_error_count_is_announced_again(app):
	set_cfg(app, "general", demo_mode=False)
	c = HealthCollector(app)
	q = app.bus.subscribe()
	await c.after({"disks": {"NAS": [drive(io_errors=7)]}})
	await c.after({"disks": {"NAS": [drive(io_errors=7, temp_c=40)]}})  # temp alone: quiet
	await c.after({"disks": {"NAS": [drive(io_errors=9)]}})
	assert [q.get_nowait().kind for _ in range(q.qsize())] == ["infra_issue", "infra_issue"]
	await c.after({"disks": {"NAS": [drive(serial="NEW-DRIVE")]}})  # replaced
	assert q.get_nowait().kind == "infra_recovered"


async def test_collect_reads_smart_and_keeps_going_when_it_fails(app, monkeypatch):
	set_cfg(app, "general", demo_mode=False)
	c = HealthCollector(app)

	async def boom(dev):
		raise httpx.ConnectError("refused")

	monkeypatch.setattr(health, "read_smart", boom)
	monkeypatch.setattr(app, "secret", lambda name: "")
	out = await c.collect()
	assert out["disks"] == {} and out["smart_errors"]["NAS"].startswith("ConnectError")

	async def ok(dev):
		return [drive()]

	monkeypatch.setattr(health, "read_smart", ok)
	assert (await c.collect())["disks"] == {"NAS": [drive()]}


def test_offline_device_reports_no_storage():
	assert health_issues({}, devices(("storage2", 99), ok=False), CFG, TZ) == {}


# ---------- reading Proxmox ----------


def tasks_api(tasks, log_lines):
	def handler(req: httpx.Request) -> httpx.Response:
		if req.url.path == "/api2/json/nodes":
			return httpx.Response(200, json={"data": [{"node": "pve", "status": "online"}]})
		if req.url.path == "/api2/json/nodes/pve/tasks":
			assert req.url.params["typefilter"] == "vzdump"
			return httpx.Response(200, json={"data": tasks})
		if req.url.path.endswith("/log"):
			return httpx.Response(
				200, json={"data": [{"n": i, "t": t} for i, t in enumerate(log_lines)]}
			)
		return httpx.Response(404)

	return httpx.MockTransport(handler)


async def test_read_backups_keeps_the_latest_run_per_guest(monkeypatch):
	tasks = [
		{"upid": "U3", "id": "105", "starttime": 300, "endtime": 310, "status": "OK"},
		{"upid": "U1", "id": "105", "starttime": 100, "endtime": 110, "status": "job errors"},
		{"upid": "U2", "id": "", "starttime": 200, "endtime": 260, "status": "job errors"},
		{"upid": "U4", "id": "106", "starttime": 400},  # still running: listed last
	]
	log = ["INFO: starting", "ERROR: Backup of VM 107 failed - no space left", "INFO: done"]
	real = httpx.AsyncClient
	monkeypatch.setattr(
		health.httpx, "AsyncClient", lambda **kw: real(transport=tasks_api(tasks, log), **kw)
	)
	dev = SimpleNamespace(url="https://pve:8006", proxmox_token_id="t@pve!x", verify_tls=False)
	got = await health.read_backups(dev, "secret", since=0)
	assert [(b["guest"], b["status"]) for b in got] == [
		("", "job errors"),
		("105", "OK"),
		("106", "RUNNING"),
	]
	assert got[0]["errors"] == ["ERROR: Backup of VM 107 failed - no space left"]
	assert "errors" not in got[1]


# ---------- store, events, orb, brief ----------


@pytest.fixture
def collector(app):
	set_cfg(app, "general", demo_mode=False)
	return HealthCollector(app)


async def test_new_alerts_are_announced_once_and_clear_by_themselves(app, collector):
	q = app.bus.subscribe()
	data = {"backups": {"PVE": [FAILED]}}
	await collector.after(data)
	await collector.after(data)  # same failed run: no second announcement
	events = [q.get_nowait() for _ in range(q.qsize())]
	assert [e.kind for e in events] == ["infra_issue"]

	await collector.after({**data, "backups": {"PVE": [{**FAILED, "upid": "U-next"}]}})
	assert q.get_nowait().kind == "infra_issue"  # it failed again the next night

	await collector.after({"backups": {"PVE": [{**FAILED, "status": "OK"}]}})
	assert q.get_nowait().kind == "infra_recovered"
	assert app.store.get(INFRA_ISSUES_KEY) == []


async def test_orb_brief_and_footer(app, collector):
	app.store.source_ok("devices", devices(("storage2", 88)))
	await collector.after({"backups": {"PVE": [FAILED]}})
	snap = build(app)
	assert snap["mood"] == "alert"
	assert any(r.startswith("proxmox: Proxmox backup on pve") for r in snap["mood_reasons"])
	# Warnings don't turn the orb amber, but they are in the overview for the brief.
	assert not any("storage2" in r for r in snap["mood_reasons"])
	assert [i["level"] for i in snap["infra_issues"]] == ["alert", "warn"]
	assert any(line.startswith("Heads up: Proxmox backup") for line in ticker_lines(snap))


async def test_storage_warning_alone_keeps_the_orb_calm(app, collector):
	app.store.source_ok("devices", devices(("storage2", 88)))
	await collector.after({"backups": {}})
	snap = build(app)
	assert snap["mood"] != "alert" and snap["infra_issues"][0]["level"] == "warn"


def test_brief_and_daily_report_are_told_to_include_it(app):
	from cybernet.agents import prompts

	assert "infra_issues" in prompts.brief_request("Alex", "Wed 07:00")
	assert "Homelab health" in prompts.scribe(app.config)


# ---------- emails ----------


@pytest.fixture
def gw(app):
	set_cfg(app, "general", demo_mode=False)
	set_cfg(app, "graph", enabled=True)
	return Gateway(app, mailer=FakeMailer())


async def test_alert_email_has_log_lines_and_links(app, gw):
	set_cfg(app, "general", demo_mode=False, console_url="https://cc.example.net/")
	w = InfraWatch(app, gw)
	issues = health_issues({"backups": {"PVE": [FAILED]}}, devices(("storage2", 88)), CFG, TZ)
	await w.handle(list(issues.values()))
	((subject, html),) = gw.mailer.sent  # the warning isn't emailed
	assert "Incident" in subject and "Proxmox backup on pve" in subject
	assert "unable to open file" in html
	assert 'href="https://cc.example.net/config"' in html
	assert 'href="https://proxmox:8006"' in html  # Proxmox, from devices config


async def test_report_links_come_from_config_only(app, gw):
	res = await gw.call(
		WATCHDOG,
		"email_report",
		{"title": "t", "body": "b", "kind": "incident", "links": ["console", "sonarr"]},
	)
	assert res.status == "executed", res.message
	html = gw.mailer.sent[-1][1]
	assert 'href="http://sonarr:8989"' in html and ">Open the console<" in html
	bad = await gw.call(
		WATCHDOG,
		"email_report",
		{"title": "t", "body": "b", "kind": "incident", "links": ["https://evil.example"]},
	)
	assert bad.status == "denied"


def test_link_footer_escapes_and_skips_odd_urls():
	out = mailfmt.links([("A&B", 'https://x/"y'), ("js", "javascript:alert(1)")])
	assert "A&amp;B" in out and "&quot;y" in out and "javascript" not in out
	assert mailfmt.links([]) == ""


def test_unset_urls_are_dropped(app):
	set_cfg(app, "jellyfin", url="")
	assert [label for label, _ in links.resolve(app, ["jellyfin", "sonarr", "console"])] == [
		"Open the console",
		"Sonarr",
	]


async def test_an_outage_is_one_email_with_the_right_advice_per_issue(app, gw):
	w = InfraWatch(app, gw)
	alerts = [
		{
			"key": "device:PVE",
			"level": "alert",
			"source": "proxmox",
			"message": "PVE is reachable but its API isn't answering (timed out) for 5 min",
		},
		{
			"key": "env:arrstack",
			"level": "alert",
			"source": "portainer",
			"message": "Portainer can't reach environment arrstack for 5 min",
		},
		{
			"key": "raid:NAS:md4",
			"level": "alert",
			"source": "storage",
			"message": "NAS RAID /Volume5 (md4) is degraded: 1 of 2 drives active",
		},
		{"key": "stopped:arrstack", "level": "warn", "source": "portainer", "message": "x"},
	]
	await w.handle(alerts)
	((subject, html),) = gw.mailer.sent  # one email; the warning isn't in it
	assert "3 homelab alerts" in subject
	assert "once Portainer can reach the environment again" in html
	assert "once the array has all its drives again" in html
	assert "under the warning line" not in html and ">Portainer<" in html
