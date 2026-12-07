"""Proxmox guests: arrstack (106) sat stopped with 'lock: snapshot' for hours on 11-21."""

from types import SimpleNamespace

import httpx

from cybernet.collectors import health


class Cfg:
	storage_warn_pct, storage_alert_pct, disk_temp_warn_c, backup_stuck_hours = 85, 95, 55, 4


GUESTS = [
	{
		"node": "pve",
		"kind": "lxc",
		"id": "105",
		"name": "infra",
		"status": "running",
		"lock": None,
		"onboot": True,
	},
	{
		"node": "pve",
		"kind": "lxc",
		"id": "106",
		"name": "arrstack",
		"status": "stopped",
		"lock": "snapshot",
		"onboot": True,
	},
	{
		"node": "pve",
		"kind": "lxc",
		"id": "109",
		"name": "scratch",
		"status": "stopped",
		"lock": None,
		"onboot": False,
	},
]


def issues(backups=None):
	data = {"guests": {"PVE": GUESTS}, "backups": {"PVE": backups or []}}
	return health.health_issues(data, None, Cfg, "UTC")


def test_stopped_onboot_guest_and_stale_lock_are_alerts():
	out = issues()
	g = out["guest:pve:106"]
	assert g["level"] == "alert" and "LXC 106 (arrstack)" in g["message"]
	assert "stopped, locked (snapshot)" in g["message"]
	lock = out["guest-lock:pve:106"]
	assert lock["level"] == "alert" and "pct unlock 106" in lock["message"]
	assert "guest:pve:109" not in out  # not set to start on boot: stopped is fine
	assert "guest:pve:105" not in out


def test_lock_during_a_running_backup_is_normal():
	running = [{"node": "pve", "guest": "106", "upid": "U", "start": 0, "status": "RUNNING"}]
	out = health.health_issues(
		{"guests": {"PVE": GUESTS}, "backups": {"PVE": running}},
		None,
		type("C", (), {**Cfg.__dict__, "backup_stuck_hours": 10**9}),
		"UTC",
	)
	assert "guest-lock:pve:106" not in out


def test_unreadable_guests_warn():
	out = health.health_issues({"guest_errors": {"PVE": "ReadTimeout: "}}, None, Cfg, "UTC")
	assert out["guest-read:PVE"]["level"] == "warn"


async def test_read_guests_uses_config_for_onboot_and_lock(monkeypatch):
	def handler(req: httpx.Request) -> httpx.Response:
		path = req.url.path
		if path == "/api2/json/nodes":
			return httpx.Response(200, json={"data": [{"node": "pve", "status": "online"}]})
		if path == "/api2/json/nodes/pve/lxc":
			return httpx.Response(
				200,
				json={
					"data": [
						{"vmid": 106, "name": "arrstack", "status": "stopped"},
						{"vmid": 900, "name": "tmpl", "status": "stopped", "template": 1},
					]
				},
			)
		if path == "/api2/json/nodes/pve/qemu":
			return httpx.Response(200, json={"data": []})
		if path == "/api2/json/nodes/pve/lxc/106/config":
			return httpx.Response(200, json={"data": {"onboot": 1, "lock": "snapshot"}})
		return httpx.Response(404)

	real = httpx.AsyncClient
	monkeypatch.setattr(
		health.httpx,
		"AsyncClient",
		lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
	)
	dev = SimpleNamespace(url="https://pve:8006", proxmox_token_id="t@pve!x", verify_tls=False)
	(g,) = await health.read_guests(dev, "s")  # the template is skipped
	assert (g["id"], g["onboot"], g["lock"], g["status"]) == ("106", True, "snapshot", "stopped")
