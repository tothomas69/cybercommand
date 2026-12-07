"""Presence from Kea leases: a phone that renews its lease is home."""

import json
import time

import httpx
import respx

from cybernet.collectors import kea as kea_mod
from cybernet.collectors.kea import (
	KeaCollector,
	check_presence,
	is_home,
	lease_presence,
	ping_host,
)

from .conftest import set_cfg

KEA = "http://kea:8004/"
PHONE = "02:00:00:aa:bb:cc"


def lease(seen_ago, valid=600, state=0, ip="10.0.0.50", now=None):
	now = time.time() if now is None else now
	return {"ip-address": ip, "cltt": now - seen_ago, "valid-lft": valid, "state": state}


def test_lease_presence_uses_half_lifetime_plus_grace():
	now = time.time()
	# 600 s lease: renews every 300 s, so 300 + 600 grace = 900 s before "away"
	assert lease_presence(lease(299, now=now), now, 600)["here"] is True
	assert lease_presence(lease(899, now=now), now, 600)["here"] is True
	assert lease_presence(lease(901, now=now), now, 600)["here"] is False
	assert lease_presence(lease(10, state=2, now=now), now, 600)["here"] is False  # reclaimed


def kea_mock(leases_by_mac, lease_result=0):
	def respond(request):
		body = json.loads(request.content)
		if body["command"] == "statistic-get-all":
			args = {
				"subnet[1].assigned-addresses": [[3, "t"]],
				"subnet[1].total-addresses": [[20, "t"]],
			}
			return httpx.Response(200, json=[{"result": 0, "arguments": args}])
		mac = body["arguments"]["hw-address"]
		found = leases_by_mac.get(mac)
		if lease_result != 0:
			return httpx.Response(200, json=[{"result": lease_result, "text": "unknown command"}])
		if not found:
			return httpx.Response(200, json=[{"result": 3, "text": "0 IPv4 lease(s) found."}])
		return httpx.Response(200, json=[{"result": 0, "arguments": {"leases": found}}])

	return respx.post(KEA).mock(side_effect=respond)


def fake_ping(monkeypatch, answer):
	pinged = []

	async def ping(ip):
		pinged.append(ip)
		return answer

	monkeypatch.setattr(kea_mod, "ping_host", ping)
	return pinged


@respx.mock
async def test_poll_reads_leases_but_never_pings_the_phone(app, monkeypatch):
	set_cfg(app, "kea", presence_macs=[PHONE.upper()])  # case is normalised
	kea_mock({PHONE: [lease(60, ip="10.0.0.50")]})
	pinged = fake_ping(monkeypatch, True)
	for _ in range(3):
		assert await KeaCollector(app).run_once()
	assert pinged == []  # 60 s polls are Kea-only: no knock, no ping, no battery cost
	data = app.store.source("kea")["data"]
	assert data["leases"] == 3  # counts still collected
	dev = data["presence"]["devices"][0]
	assert dev["mac"] == PHONE and dev["ip"] == "10.0.0.50" and dev["here"] is True


async def poll_then_check(app, monkeypatch, phone_leases, answer, macs=(PHONE,)):
	set_cfg(app, "kea", presence_macs=list(macs))
	with respx.mock:
		kea_mock(phone_leases)
		assert await KeaCollector(app).run_once()
	pinged = fake_ping(monkeypatch, answer)
	return await check_presence(app), pinged


async def test_ping_reply_means_home(app, monkeypatch):
	result, pinged = await poll_then_check(app, monkeypatch, {PHONE: [lease(60)]}, True)
	assert pinged == ["10.0.0.50"]  # the IP comes from the lease: no static address needed
	assert result["state"] == "home" and result["home"] is True
	assert app.store.get("presence_last")["state"] == "home"


async def test_ping_reply_beats_an_old_lease(app, monkeypatch):
	# Long lease, phone renewed hours ago, but it answers: home.
	result, _ = await poll_then_check(
		app, monkeypatch, {PHONE: [lease(5 * 3600, valid=6 * 3600)]}, True
	)
	assert result["home"] is True


async def test_silent_phone_with_recent_lease_is_probably_home(app, monkeypatch):
	# Asleep on the nightstand: no ping reply, but its lease is current.
	result, _ = await poll_then_check(
		app, monkeypatch, {PHONE: [lease(3600, valid=6 * 3600)]}, False
	)  # 6 h lease renews every 3 h
	assert result["state"] == "probably" and result["home"] is None  # speak and email


async def test_silent_phone_with_stale_or_no_lease_is_away(app, monkeypatch):
	result, pinged = await poll_then_check(
		app, monkeypatch, {PHONE: [lease(5000)]}, False, macs=(PHONE, "aa:bb:cc:dd:ee:ff")
	)  # 600 s lease, silent for 83 min; second phone has no lease at all
	assert result["state"] == "away" and result["home"] is False
	assert pinged == ["10.0.0.50"]  # nothing to ping without a lease
	assert await is_home(app) is False


async def test_no_ping_binary_falls_back_to_lease(app, monkeypatch):
	result, _ = await poll_then_check(app, monkeypatch, {PHONE: [lease(60)]}, None)
	assert result["state"] == "probably"


async def test_ping_host_rejects_non_addresses():
	assert await ping_host("8.8.8.8; rm -rf /") is None
	assert await ping_host("") is None


async def test_ping_host_runs_ping_and_reads_exit_code(monkeypatch):
	calls = []

	class Proc:
		def __init__(self, code):
			self.code = code

		async def wait(self):
			return self.code

	codes = iter([1, 0])  # first try lost, second answered

	async def fake_exec(*argv, **kw):
		calls.append(argv)
		return Proc(next(codes))

	monkeypatch.setattr(kea_mod, "_knock", lambda ip: calls.append(("knock", ip)))
	monkeypatch.setattr(kea_mod.asyncio, "create_subprocess_exec", fake_exec)
	monkeypatch.setattr(kea_mod.asyncio, "sleep", _no_sleep)
	assert await ping_host("10.0.0.50") is True
	assert calls[0] == ("knock", "10.0.0.50")
	assert calls[1] == ("ping", "-c", "1", "-W", "1", "10.0.0.50") and len(calls) == 3


async def test_ping_permission_error_is_unknown_not_away(monkeypatch):
	class Proc:
		async def wait(self):
			return 2  # "ping: socket: Operation not permitted"

	async def fake_exec(*argv, **kw):
		return Proc()

	monkeypatch.setattr(kea_mod, "_knock", lambda ip: None)
	monkeypatch.setattr(kea_mod.asyncio, "create_subprocess_exec", fake_exec)
	assert await ping_host("10.0.0.50") is None


async def _no_sleep(_):
	return None


@respx.mock
async def test_missing_hook_means_unknown_not_a_failed_collector(app):
	set_cfg(app, "kea", presence_macs=[PHONE])
	kea_mock({}, lease_result=2)  # lease_cmds hook not loaded
	assert await KeaCollector(app).run_once()  # lease counts still succeed
	assert await is_home(app) is None
	assert "unknown command" in app.store.source("kea")["data"]["presence"]["error"]


def test_presence_is_off_until_a_phone_is_set(app):
	from cybernet.config import RuntimeConfig

	assert app.config.kea.presence_macs == []
	old = RuntimeConfig().model_dump(mode="json")
	del old["kea"]["presence_macs"]  # a config saved before presence existed
	assert RuntimeConfig.model_validate(old).kea.presence_macs == []


async def test_unknown_when_not_configured_or_stale(app, monkeypatch):
	fake_ping(monkeypatch, True)
	set_cfg(app, "kea", presence_macs=[])
	assert (await check_presence(app))["reason"] == "no presence phones set"
	set_cfg(app, "kea", presence_macs=[PHONE])
	assert (await check_presence(app))["reason"] == "Kea has not reported leases yet"
	app.store.source_ok(
		"kea",
		{
			"leases": 3,
			"presence": {
				"devices": [{"mac": PHONE, "here": True, "seen_s": 5, "ip": "10.0.0.50"}],
				"error": None,
			},
		},
	)
	assert await is_home(app) is True
	app.store.execute("UPDATE sources SET last_ok = last_ok - 3600 WHERE name = 'kea'")
	assert (await check_presence(app))["reason"] == "Kea lease data is stale"


async def test_console_test_presence_button(app, monkeypatch):
	from types import SimpleNamespace

	from cybernet.api.routes import AUTO_TEST_TARGETS, run_test

	assert "presence" not in AUTO_TEST_TARGETS  # never pinged by the background checks
	await poll_then_check(app, monkeypatch, {PHONE: [lease(120)]}, False)
	out = await run_test(SimpleNamespace(app=app, collectors={}), "presence")
	assert out["ok"] and out["summary"].startswith("PROBABLY: 02:00:00:aa:bb:cc at 10.0.0.50")
	assert "ping silent" in out["summary"] and "renewed 2 min ago" in out["summary"]
