"""Uptime Kuma: /metrics parsing, health issues, and the webhook."""

import time

from cybernet.collectors import kuma
from cybernet.collectors.health import platform_issues

from .conftest import set_cfg
from .test_api import client, login  # noqa: F401, F811 - client is a fixture

METRICS = """# HELP monitor_status Monitor Status (1 = UP, 0= DOWN, 2= PENDING, 3= MAINTENANCE)
# TYPE monitor_status gauge
monitor_status{monitor_id="1",monitor_name="Plex",monitor_type="http",monitor_url="http://10.0.0.213:32400",monitor_hostname="null",monitor_port="null"} 1
monitor_status{monitor_id="2",monitor_name="Gitea \\"web\\"",monitor_type="http",monitor_url="https://gitea.example.com",monitor_hostname="null",monitor_port="null"} 0
monitor_status{monitor_id="3",monitor_name="NAS",monitor_type="ping",monitor_url="",monitor_hostname="10.0.0.252",monitor_port="null"} 3
monitor_response_time{monitor_id="1",monitor_name="Plex",monitor_type="http",monitor_url="http://10.0.0.213:32400",monitor_hostname="null",monitor_port="null"} 42
monitor_cert_days_remaining{monitor_id="2",monitor_name="Gitea \\"web\\"",monitor_type="http",monitor_url="https://gitea.example.com",monitor_hostname="null",monitor_port="null"} 9
monitor_cert_is_valid{monitor_id="2",monitor_name="Gitea \\"web\\"",monitor_type="http",monitor_url="https://gitea.example.com",monitor_hostname="null",monitor_port="null"} 1
monitor_uptime_ratio{monitor_id="1",monitor_name="Plex",window="1d"} 0.9987
monitor_uptime_ratio{monitor_id="1",monitor_name="Plex",window="30d"} 0.95
"""


def test_parse_metrics():
	mons = kuma.parse_metrics(METRICS)
	assert [m["status"] for m in mons] == ["down", "maintenance", "up"]  # down first
	gitea, nas, plex = mons
	assert (
		gitea["name"] == 'Gitea "web"' and gitea["cert_days"] == 9 and gitea["cert_valid"] is True
	)
	assert nas["target"] == "10.0.0.252"
	assert plex["response_ms"] == 42 and plex["uptime_1d"] == 99.87


def _issues(app, data, first_seen):
	app.store.source_ok("kuma", data)
	sources = app.store.sources()
	fail_since = {}
	platform_issues(None, None, sources, fail_since, grace=120, now=first_seen, config=app.config)
	return platform_issues(
		None, None, sources, fail_since, grace=120, now=first_seen + 300, config=app.config
	)


def test_down_monitor_and_expiring_cert_become_issues(app):
	set_cfg(app, "kuma", enabled=True)
	mons = kuma.parse_metrics(METRICS)
	issues = _issues(app, {"monitors": mons, "counts": {}, "total": 3}, time.time())
	assert issues["kuma:2"]["level"] == "alert" and "down for 5 min" in issues["kuma:2"]["message"]
	assert issues["kuma-cert:2"]["level"] == "warn" and "9 days" in issues["kuma-cert:2"]["message"]
	assert not any(k.endswith(":1") or k.endswith(":3") for k in issues)  # up / maintenance: fine


def test_kuma_off_means_no_issues(app):
	mons = kuma.parse_metrics(METRICS)
	issues = _issues(app, {"monitors": mons, "counts": {}, "total": 3}, time.time())
	assert not [k for k in issues if k.startswith("kuma")]


def test_webhook_needs_the_token_and_only_triggers_a_poll(client, monkeypatch):  # noqa: F811
	login(client)
	app = client.services.app
	set_cfg(app, "kuma", enabled=True)
	app.vault.set("kuma_webhook_token", "hook-secret", actor="test")
	polls = []

	async def poll():
		polls.append(1)
		return True

	monkeypatch.setattr(client.services.collectors["kuma"], "run_once", poll)
	r = client.post(
		"/api/kuma/webhook", json={"msg": "x"}, headers={"Authorization": "Bearer nope"}
	)
	assert r.status_code == 401 and polls == []
	r = client.post(
		"/api/kuma/webhook",
		json={"heartbeat": {"status": 0}, "monitor": {"name": "<script>"}, "msg": "down"},
		headers={"Authorization": "Bearer hook-secret"},
	)
	assert r.status_code == 200 and r.json() == {"refreshed": True} and polls == [1]
