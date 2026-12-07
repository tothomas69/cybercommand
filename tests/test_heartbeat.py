"""Off-host heartbeat: healthchecks.io and Uptime Kuma push, up and down."""

import httpx

from cybernet.collectors.health import INFRA_ISSUES_KEY
from cybernet.heartbeat import Heartbeat, ping_request

from .conftest import set_cfg


def test_healthchecks_style():
	assert ping_request("https://hc-ping.com/abc", []) == ("GET", "https://hc-ping.com/abc", None)
	m, url, body = ping_request("https://hc-ping.com/abc/", ["arrstack down", "NAS RAID"])
	assert (m, url) == ("POST", "https://hc-ping.com/abc/fail")
	assert body == "arrstack down; NAS RAID"


def test_kuma_style_keeps_other_params():
	m, url, _ = ping_request("https://kuma.lan/api/push/TOK?status=up&msg=OK&ping=", ["x"])
	assert m == "GET" and "status=down" in url and "msg=x" in url and "ping=" in url
	_, url, _ = ping_request("https://kuma.lan/api/push/TOK", [])
	assert "status=up" in url and "msg=OK" in url


async def test_beat_reports_open_alerts(app):
	set_cfg(app, "general", demo_mode=False)
	seen = []

	def handler(req):
		seen.append((req.method, str(req.url), req.content.decode()))
		return httpx.Response(200)

	hb = Heartbeat(app, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
	assert await hb.beat() is None  # no URL in the vault: off
	app.vault.set("heartbeat_url", "https://hc-ping.com/u1", actor="test")
	assert await hb.beat() == "up" and seen[-1][:2] == ("GET", "https://hc-ping.com/u1")
	app.store.put(
		INFRA_ISSUES_KEY,
		[
			{"key": "env:arrstack", "level": "alert", "message": "arrstack unreachable"},
			{"key": "stopped:x", "level": "warn", "message": "not sent"},
		],
	)
	assert await hb.beat() == "down"
	assert seen[-1] == ("POST", "https://hc-ping.com/u1/fail", "arrstack unreachable")


async def test_a_dead_heartbeat_service_never_raises(app):
	set_cfg(app, "general", demo_mode=False)
	app.vault.set("heartbeat_url", "https://hc-ping.com/u1", actor="test")

	def boom(req):
		raise httpx.ConnectError("no route")

	hb = Heartbeat(app, httpx.AsyncClient(transport=httpx.MockTransport(boom)))
	assert await hb.beat() == "up"  # tried; the failure is logged, not raised
