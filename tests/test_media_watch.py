"""Download health: detection, the restart rules, and the watchdog's fix-or-escalate flow."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from cybernet.collectors import media
from cybernet.collectors.media import MEDIA_ISSUES_KEY, ArrClient, MediaCollector, media_issues
from cybernet.gateway.gateway import WATCHDOG, Gateway
from cybernet.mediawatch import MediaWatch
from cybernet.snapshot import build

from .conftest import put_stacks, set_cfg, stack
from .test_email_report import FakeMailer

CFG = SimpleNamespace(low_disk_gb=20)


def arr(health=(), stuck=0, warned=0):
	return {
		"health": list(health),
		"queue_stuck": {"count": stuck, "titles": ["Show S01E01"] * stuck},
		"queue_warned": {"count": warned, "titles": ["Film (2024)"] * warned},
	}


DL_DOWN = {
	"type": "error",
	"source": "DownloadClientCheck",
	"message": "Unable to communicate with NZBGet",
}
NZB_OK = {"paused": False, "queue": 3, "free_gb": 500, "rate_kbs": 0}


# ---------- detection ----------


def test_download_client_problems_are_fixable():
	found = media_issues(
		{
			"tv": arr([DL_DOWN], stuck=3),
			"movie": {"error": "ConnectTimeout"},
			"nzbget": {"error": "ConnectError"},
		},
		CFG,
	)
	assert {k: v["fixable"] for k, v in found.items()} == {
		"tv:health:DownloadClientCheck": True,
		"tv:queue_stuck": True,
		"movie:unreachable": True,  # restarting Radarr can fix that
		"nzbget:unreachable": True,
	}
	assert "3 download(s) waiting" in found["tv:queue_stuck"]["message"]


def test_problems_a_restart_cant_fix_are_not():
	other = {"type": "warning", "source": "RootFolderCheck", "message": "Missing root folder /tv"}
	found = media_issues(
		{
			"tv": arr([other], warned=2),
			"movie": {"error": "HTTPStatusError: 401 Unauthorized", "auth": True},
			"nzbget": {**NZB_OK, "paused": True, "free_gb": 5},
		},
		CFG,
	)
	assert not any(i["fixable"] for i in found.values())
	assert set(found) == {
		"tv:health:RootFolderCheck",
		"tv:queue_warned",
		"movie:login",
		"nzbget:paused",
		"nzbget:disk",
	}


def test_refused_nzbget_login_needs_tom_not_a_restart():
	"""cybercommand's own NZBGet password being wrong isn't NZBGet being down."""
	login = {"error": "PermissionError: NZBGet refused the username/password", "auth": True}
	found = media_issues({"tv": arr(), "nzbget": login}, CFG)
	assert list(found) == ["nzbget:login"] and not found["nzbget:login"]["fixable"]
	assert "ControlPassword" in found["nzbget:login"]["message"]


def test_failure_marks_refused_logins():
	req = httpx.Request("GET", "http://sonarr/api/v3/queue")
	for code, auth in ((401, True), (403, True), (500, False)):
		exc = httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))
		assert bool(media.failure(exc).get("auth")) is auth
	assert media.failure(PermissionError("refused"))["auth"] is True
	assert "auth" not in media.failure(httpx.ConnectError("refused"))


def test_healthy_pipeline_has_no_issues():
	notice = {"type": "notice", "source": "UpdateCheck", "message": "New version"}
	assert media_issues({"tv": arr([notice]), "movie": arr(), "nzbget": NZB_OK}, CFG) == {}


def test_queue_state_reads_either_field():
	assert ArrClient._state({"status": "downloadClientUnavailable"}) == "downloadClientUnavailable"
	assert (
		ArrClient._state({"status": "queued", "trackedDownloadState": "downloadClientUnavailable"})
		== "downloadClientUnavailable"
	)


async def test_issue_must_persist_before_it_is_confirmed(app):
	c = MediaCollector(app)
	q = app.bus.subscribe()
	bad = {"tv": arr([DL_DOWN]), "nzbget": NZB_OK}
	await c.after(bad)
	assert app.store.get(MEDIA_ISSUES_KEY, []) == [] and q.empty()  # one poll: could be a blip
	await c.after(bad)
	ev = q.get_nowait()
	assert (
		ev.kind == "media_unhealthy"
		and ev.data["issues"][0]["key"] == "tv:health:DownloadClientCheck"
	)
	await c.after(bad)
	assert q.empty()  # still broken: no repeat event
	await c.after({"tv": arr(), "nzbget": NZB_OK})
	ev = q.get_nowait()
	assert ev.kind == "media_recovered" and app.store.get(MEDIA_ISSUES_KEY) == []


INDEXER_BACKOFF = {
	"type": "warning",
	"source": "IndexerStatusCheck",
	"message": "Indexers unavailable due to failures: NZBFinder",
}


async def test_indexer_backoff_must_last_backoff_alert_minutes(app):
	set_cfg(app, "media", interval_seconds=120, watch_polls=2, backoff_alert_minutes=60)
	c = MediaCollector(app)
	q = app.bus.subscribe()
	bad = {"tv": arr([INDEXER_BACKOFF]), "nzbget": NZB_OK}
	for _ in range(29):  # 58 minutes: a routine backoff, not worth telling the owner
		await c.after(bad)
	assert q.empty() and app.store.get(MEDIA_ISSUES_KEY, []) == []
	await c.after({"tv": arr(), "nzbget": NZB_OK})  # cleared on its own: streak resets
	for _ in range(29):
		await c.after(bad)
	assert q.empty()
	await c.after(bad)  # 60 minutes in a row
	ev = q.get_nowait()
	assert ev.kind == "media_unhealthy"
	assert ev.data["issues"][0]["key"] == "tv:health:IndexerStatusCheck"


async def test_long_term_indexer_failure_still_alerts_after_watch_polls(app):
	set_cfg(app, "media", watch_polls=2, backoff_alert_minutes=60)
	c = MediaCollector(app)
	q = app.bus.subscribe()
	long_term = INDEXER_BACKOFF | {"source": "IndexerLongTermStatusCheck"}
	bad = {"tv": arr([long_term]), "nzbget": NZB_OK}
	await c.after(bad)
	await c.after(bad)
	assert q.get_nowait().kind == "media_unhealthy"


async def test_orb_and_overview_show_download_issues(app):
	c = MediaCollector(app)
	set_cfg(app, "media", watch_polls=1)
	await c.after({"tv": arr([DL_DOWN]), "nzbget": NZB_OK})
	snap = build(app)
	assert snap["mood"] == "alert"
	assert any(r.startswith("downloads: Sonarr") for r in snap["mood_reasons"])
	assert snap["media_issues"][0]["fixable"] is True


async def test_refused_login_is_listed_but_keeps_the_orb_calm(app):
	c = MediaCollector(app)
	set_cfg(app, "media", watch_polls=1)
	login = {"error": "PermissionError: refused", "auth": True}
	await c.after({"tv": arr(), "nzbget": login})
	snap = build(app)
	assert [i["message"][:6] for i in snap["media_issues"]] == ["NZBGet"]  # still visible
	assert not any(r.startswith("downloads:") for r in snap["mood_reasons"])


async def test_confirmed_issue_clears_on_the_first_clean_poll(app):
	c = MediaCollector(app)
	set_cfg(app, "media", watch_polls=1)
	q = app.bus.subscribe()
	await c.after({"tv": arr(stuck=3), "nzbget": NZB_OK})
	await c.after({"tv": arr(), "nzbget": NZB_OK})
	kinds = [q.get_nowait().kind for _ in range(q.qsize())]
	assert kinds[-1] == "media_recovered" and app.store.get(MEDIA_ISSUES_KEY) == []
	assert build(app)["mood"] != "alert"


# ---------- the gateway rule ----------


def arrstack(nzbget=True):
	s = stack(state="ONLINE", health="up")
	# stack() already has sonarr (c1) and radarr (c2).
	for cid, name in [("nz1", "nzbget")] if nzbget else []:
		s["containers"].append(
			{
				"id": cid,
				"name": name,
				"image": name,
				"health": "up",
				"status": "Up",
				"age_seconds": 9999,
			}
		)
	return s


class FakePortainer:
	def __init__(self):
		self.restarted = []

	async def restart_container(self, endpoint, cid):
		self.restarted.append((endpoint, cid))

	async def close(self):
		pass


@pytest.fixture
def gw(app, monkeypatch):
	set_cfg(app, "general", demo_mode=False)  # the real paths, not the simulations
	put_stacks(app, arrstack())
	set_cfg(app, "graph", enabled=True)
	g = Gateway(app, mailer=FakeMailer())
	fake = FakePortainer()
	monkeypatch.setattr(g, "_portainer", lambda: fake)
	g.fake = fake
	return g


async def test_restart_hits_only_the_nzbget_container(gw):
	res = await gw.call(WATCHDOG, "restart_download_client", {}, reason="client down")
	assert res.status == "executed", res.message
	assert gw.fake.restarted == [(3, "nz1")]  # healthy in Docker's eyes, restarted anyway


async def test_restart_refuses_parameters(gw):
	res = await gw.call(WATCHDOG, "restart_download_client", {"container": "sonarr"})
	assert res.status == "denied" and gw.fake.restarted == []


async def test_missing_container_is_denied(app, gw):
	put_stacks(app, arrstack(nzbget=False))
	res = await gw.call(WATCHDOG, "restart_download_client", {})
	assert res.status == "denied" and "No 'nzbget' container" in res.message


async def test_cooldown_and_daily_limit(app, gw):
	assert (await gw.call(WATCHDOG, "restart_download_client", {})).status == "executed"
	again = await gw.call(WATCHDOG, "restart_download_client", {})
	assert again.status == "denied" and "already restarted" in again.message
	# Alex approving a request is a deliberate retry, so the cooldown doesn't stop him.
	assert (await gw.call("owner", "restart_download_client", {})).status == "executed"
	set_cfg(app, "media", fix_cooldown_minutes=5, fix_daily_limit=2)
	app.store.execute("UPDATE audit SET ts = ts - 3600 WHERE action = 'restart_download_client'")
	limited = await gw.call(WATCHDOG, "restart_download_client", {})
	assert limited.status == "denied" and "limit" in limited.message


async def test_app_restart_hits_only_that_app(gw):
	res = await gw.call(WATCHDOG, "restart_media_app", {"kind": "tv"}, reason="stuck")
	assert res.status == "executed", res.message
	assert gw.fake.restarted == [(3, "c1")]
	for bad in ({"kind": "nzbget"}, {"kind": "tv", "container": "plex"}, {}):
		assert (await gw.call(WATCHDOG, "restart_media_app", bad)).status == "denied"
	assert gw.fake.restarted == [(3, "c1")]


async def test_app_restart_cooldown_is_per_app(gw):
	assert (await gw.call(WATCHDOG, "restart_media_app", {"kind": "tv"})).status == "executed"
	again = await gw.call(WATCHDOG, "restart_media_app", {"kind": "tv"})
	assert again.status == "denied" and "Sonarr was already restarted" in again.message
	assert (await gw.call(WATCHDOG, "restart_media_app", {"kind": "movie"})).status == "executed"
	# NZBGet's own cooldown is separate too.
	assert (await gw.call(WATCHDOG, "restart_download_client", {})).status == "executed"


async def test_watchdog_runs_with_agents_off_but_not_after_stand_down(app, gw):
	set_cfg(app, "agents", enabled=False)
	assert (await gw.call(WATCHDOG, "restart_download_client", {})).status == "executed"
	gw.stand_down("owner", "test")
	app.store.execute("DELETE FROM audit WHERE action = 'restart_download_client'")
	res = await gw.call(WATCHDOG, "restart_download_client", {})
	assert res.status == "denied" and "Stood down" in res.message


# ---------- the watchdog flow ----------

BROKEN = {
	"nzbget": {"error": "ConnectError: refused"},
	"tv": [{"name": "NZBGet", "ok": False, "error": "refused"}],
}
FINE = {"nzbget": NZB_OK, "tv": [{"name": "NZBGet", "ok": True, "error": ""}]}
ISSUE = {
	"key": "tv:queue_stuck",
	"app": "Sonarr",
	"message": "Sonarr: 3 download(s) waiting",
	"fixable": True,
}


class FakeCollector:
	def __init__(self, polls):
		self.polls = list(polls)

	async def collect(self):
		return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]


def watchdog(app, gw, monkeypatch, probes, polls):
	probes = list(probes)

	async def probe(_app):
		return probes.pop(0) if len(probes) > 1 else probes[0]

	async def no_recheck(self):
		return None

	async def no_sleep(_s):
		return None

	monkeypatch.setattr("cybernet.mediawatch.probe", probe)
	monkeypatch.setattr(MediaWatch, "recheck_apps", no_recheck)
	w = MediaWatch(app, gw, FakeCollector(polls))
	w.sleep = no_sleep
	return w


def steps(app):
	return [r["action"] for r in reversed(app.store.audit_rows(limit=50)) if r["actor"] == WATCHDOG]


async def test_restart_fixes_it(app, gw, monkeypatch):
	w = watchdog(app, gw, monkeypatch, [BROKEN, FINE], [{"tv": arr(), "nzbget": NZB_OK}])
	await w.handle([ISSUE])
	assert gw.fake.restarted == [(3, "nz1")]
	assert steps(app) == ["media_watch:detected", "restart_download_client", "media_watch:fixed"]
	assert app.store.requests() == [] and gw.mailer.sent == []


async def test_stale_warning_clears_without_a_restart(app, gw, monkeypatch):
	w = watchdog(app, gw, monkeypatch, [FINE], [{"tv": arr(), "nzbget": NZB_OK}])
	await w.handle([ISSUE])
	assert gw.fake.restarted == [] and steps(app)[-1] == "media_watch:cleared"


async def test_still_broken_after_every_restart_escalates_at_once(app, gw, monkeypatch):
	w = watchdog(app, gw, monkeypatch, [BROKEN], [{"tv": arr(stuck=3), "nzbget": {"error": "x"}}])
	await w.handle([ISSUE])
	# NZBGet first; when that doesn't do it, the app that's still stuck.
	assert gw.fake.restarted == [(3, "nz1"), (3, "c1")]
	(req,) = app.store.requests()
	assert req["title"] == "Downloads still broken after restarting nzbget, sonarr"
	assert req["action"] is None  # a notice: Alex isn't asked to approve restarts
	subject, html = gw.mailer.sent[0]
	assert "Incident" in subject and "Restarted nzbget, sonarr" in html
	assert "Approve" not in html
	assert ">Open the console<" in html and 'href="http://sonarr:8989"' in html


# The incident that prompted this: Sonarr's queue stuck on "download client
# unavailable" while both apps reach NZBGet fine, and only cybercommand's own NZBGet
# login refused. NZBGet must not be restarted; Sonarr must.
LOGIN_REFUSED = {
	"nzbget": {"error": "PermissionError: NZBGet refused the username/password", "auth": True},
	"tv": [{"name": "NZBGet", "ok": True, "error": ""}],
	"movie": [{"name": "NZBGet", "ok": True, "error": ""}],
}
LOGIN_ISSUE = {
	"key": "nzbget:login",
	"app": "NZBGet",
	"message": "NZBGet refused cybercommand's username/password",
	"fixable": False,
	"alert": False,
}


async def test_stuck_sonarr_is_restarted_not_nzbget(app, gw, monkeypatch):
	stuck = {"tv": arr(stuck=3), "movie": arr(), "nzbget": LOGIN_REFUSED["nzbget"]}
	clean = {"tv": arr(), "movie": arr(), "nzbget": LOGIN_REFUSED["nzbget"]}
	w = watchdog(app, gw, monkeypatch, [LOGIN_REFUSED], [stuck, stuck, stuck, clean])
	await w.handle([LOGIN_ISSUE, ISSUE])
	assert gw.fake.restarted == [(3, "c1")]
	notice = {"media_watch:escalated", "email_report"}  # the password notice to Alex
	assert [s for s in steps(app) if s not in notice] == [
		"media_watch:detected",
		"restart_media_app",
		"media_watch:fixed",
	]
	# The password problem reaches Alex as an email only: no notice holding the orb.
	assert app.store.requests() == []
	(subject, html), *_ = gw.mailer.sent
	assert "NZBGet: needs you" in subject and "clears by itself" in html


async def test_radarr_down_restarts_radarr_only(app, gw, monkeypatch):
	down = {
		"nzbget": NZB_OK,
		"tv": [{"name": "NZBGet", "ok": True, "error": ""}],
		"movie": {"error": "ConnectError: refused"},
	}
	issue = {
		"key": "movie:unreachable",
		"app": "Radarr",
		"message": "Radarr isn't answering",
		"fixable": True,
	}
	w = watchdog(app, gw, monkeypatch, [down, FINE], [{"tv": arr(), "nzbget": NZB_OK}])
	await w.handle([issue])
	assert gw.fake.restarted == [(3, "c2")]
	assert steps(app)[-1] == "media_watch:fixed" and app.store.requests() == []


async def test_refused_restart_escalates_at_once(app, gw, monkeypatch):
	set_cfg(app, "gateway", download_fix_mode="off")
	w = watchdog(app, gw, monkeypatch, [BROKEN], [{"tv": arr(stuck=3)}])
	await w.handle([ISSUE])
	(req,) = app.store.requests()
	assert "restart not allowed" in req["title"] and len(gw.mailer.sent) == 1
	assert req["action"] is None and "Refused: restart_download_client" in req["detail"]["text"]


async def test_unfixable_goes_straight_to_tom_once(app, gw, monkeypatch):
	disk = {
		"key": "nzbget:disk",
		"app": "NZBGet",
		"message": "NZBGet has only 5 GB free",
		"fixable": False,
	}
	w = watchdog(app, gw, monkeypatch, [FINE], [{}])
	await w.handle([disk])
	await w.handle([disk])
	(req,) = app.store.requests()
	assert req["action"] is None and gw.fake.restarted == []  # nothing to retry
	assert len(gw.mailer.sent) == 1  # second time: request already open, no second email


async def test_demo_mode_does_nothing(app, gw, monkeypatch):
	set_cfg(app, "general", demo_mode=True)
	w = watchdog(app, gw, monkeypatch, [BROKEN], [{}])
	await w.handle([ISSUE])
	assert gw.fake.restarted == [] and app.store.requests() == []


def test_ops_has_the_fix_tools():
	from cybernet.agents.tools import tool_defs

	names = {t["name"] for t in tool_defs("ops")}
	assert {"test_download_clients", "restart_download_client", "restart_media_app"} <= names
	chief = {t["name"] for t in tool_defs("chief")}
	assert "test_download_clients" in chief and "restart_download_client" not in chief


async def test_nzbget_client_parses_status(monkeypatch):
	c = media.NzbgetClient("http://nz:6789", "u", "p")

	async def call(method, *params):
		return {
			"status": {
				"DownloadPaused": False,
				"DownloadRate": 2048,
				"FreeDiskSpaceMB": 51200,
				"RemainingSizeMB": 700,
			},
			"listgroups": [{}, {}],
		}[method]

	monkeypatch.setattr(c, "call", call)
	assert await c.status() == {
		"paused": False,
		"rate_kbs": 2,
		"free_gb": 50,
		"remaining_mb": 700,
		"queue": 2,
		"standby": False,
	}
	await c.close()


# ---------- notices close themselves ----------


async def test_notices_close_when_the_issue_clears(app, gw, monkeypatch):
	disk = {"key": "nzbget:disk", "app": "NZBGet", "message": "5 GB free", "fixable": False}
	w = watchdog(app, gw, monkeypatch, [BROKEN], [{"tv": arr(stuck=3)}])
	await w.handle([disk, ISSUE])  # a disk notice plus "still broken after restarting"
	assert len(app.store.requests()) == 2

	app.store.put(MEDIA_ISSUES_KEY, [ISSUE])  # disk cleared, the stuck queue hasn't yet
	w.recovered([disk])
	(left,) = app.store.requests()
	assert left["title"].startswith("Downloads still broken")

	app.store.put(MEDIA_ISSUES_KEY, [])
	w.recovered([ISSUE])
	assert app.store.requests() == []
	closed = app.store.requests(status="resolved")
	assert len(closed) == 2 and {r["resolved_by"] for r in closed} == {WATCHDOG}


async def test_a_later_fix_closes_the_open_notice(app, gw, monkeypatch):
	app.store.add_request("media", "Downloads still broken", {"text": "x"}, None, "media:downloads")
	w = watchdog(app, gw, monkeypatch, [BROKEN, FINE], [{"tv": arr(), "nzbget": NZB_OK}])
	await w.handle([ISSUE])
	assert steps(app)[-2:] == ["media_watch:fixed", "request_resolved"]
	assert app.store.requests() == []


async def test_old_login_notices_close_and_stored_issues_pick_up_new_flags(app, gw, monkeypatch):
	app.store.add_request("media", "NZBGet: needs you", {"text": "x"}, None, "media:nzbget:login")
	old = {"key": "nzbget:login", "app": "NZBGet", "message": "old", "fixable": False, "since": 1}
	app.store.put(MEDIA_ISSUES_KEY, [old])  # stored by a version without the alert flag
	c = MediaCollector(app)
	await c.after({"tv": arr(), "nzbget": {"error": "PermissionError: refused", "auth": True}})
	(issue,) = app.store.get(MEDIA_ISSUES_KEY)
	assert issue["alert"] is False and issue["since"] == 1
	assert not any(r.startswith("downloads:") for r in build(app)["mood_reasons"])

	w = watchdog(app, gw, monkeypatch, [FINE], [{}])
	task = asyncio.create_task(w.loop())
	await asyncio.sleep(0)
	task.cancel()
	assert app.store.requests() == [] and build(app)["mood"] != "alert"


# ---------- what Alex should do ----------


def test_unfixable_issues_say_what_to_do():
	update = {
		"type": "warning",
		"source": "UpdateCheck",
		"message": "New update is available: v7.0.3",
	}
	odd = {"type": "warning", "source": "SomethingNewCheck", "message": "Odd"}
	found = media_issues(
		{"movie": arr([update]), "tv": arr([odd], warned=1), "nzbget": {**NZB_OK, "free_gb": 5}},
		CFG,
	)
	assert "update the arrstack stack" in found["movie:health:UpdateCheck"]["todo"].lower()
	assert found["tv:health:SomethingNewCheck"]["todo"].startswith("Open Sonarr → System → Status")
	assert "Sonarr → Activity → Queue" in found["tv:queue_warned"]["todo"]
	assert "Free up space" in found["nzbget:disk"]["todo"]


def test_fixable_issues_have_no_todo():
	found = media_issues({"tv": arr([DL_DOWN], stuck=1)}, CFG)
	assert not any("todo" in i for i in found.values())


async def test_escalation_carries_the_next_step(app, gw, monkeypatch):
	update = {
		"type": "warning",
		"source": "UpdateCheck",
		"message": "New update is available: v7.0.3",
	}
	(issue,) = media_issues({"movie": arr([update])}, CFG).values()
	w = watchdog(app, gw, monkeypatch, [FINE], [{}])
	await w.handle([issue])
	(req,) = app.store.requests()
	text = req["detail"]["text"]
	assert text.startswith(
		"Radarr: New update is available: v7.0.3\n\nWhat to do: Nothing to do in Radarr"
	)
	assert text.endswith("A restart won't fix this, so the watchdog didn't try one.")
	assert "What to do:" in gw.mailer.sent[0][1]


def test_older_notices_get_their_next_step(app, gw, monkeypatch):
	rid = app.store.add_request(
		"media",
		"Radarr: needs you",
		{
			"text": "Radarr: New update is available: v7.0.3\nA restart won't fix this, so nothing was tried."
		},
		None,
		dedupe="media:movie:health:UpdateCheck",
	)
	other = app.store.add_request(
		"media", "x", {"text": "Downloads broken"}, None, dedupe="media:downloads"
	)
	w = watchdog(app, gw, monkeypatch, [FINE], [{}])
	w.add_next_steps()
	w.add_next_steps()  # once only
	reqs = {r["id"]: r["detail"]["text"] for r in app.store.requests()}
	assert reqs[rid].count("What to do: Nothing to do in Radarr") == 1
	assert (
		reqs[rid].endswith("so the watchdog didn't try one.")
		and "nothing was tried" not in reqs[rid]
	)
	assert reqs[other] == "Downloads broken"  # no step for that one
