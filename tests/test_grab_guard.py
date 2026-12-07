"""Repeat-grab guard: the same NZB fetched over and over is stopped, and Alex is told."""

import json
import time

import httpx
import pytest

from cybernet import grabguard
from cybernet.collectors import media
from cybernet.collectors.media import ArrClient, iso_ts, queued_release, repeat_grabs
from cybernet.gateway.gateway import WATCHDOG, Gateway
from cybernet.grabguard import GrabGuard

from .conftest import set_cfg
from .test_email_report import FakeMailer

NOW = time.time()
REL = "Treasure.Island.2026.S01E05.2160p.WEB-DL"


def grab(title=REL, indexer="NZBFinder (Prowlarr)", ago=600):
	return {"title": title, "indexer": indexer, "ts": NOW - ago}


def queued(qid=7, title=REL, indexer="NZBFinder (Prowlarr)", state="downloading", ago=600):
	return {"id": qid, "title": title, "indexer": indexer, "state": state, "added": NOW - ago}


# ---------- what counts as repeating ----------


def test_repeats_are_the_same_release_from_the_same_indexer():
	grabs = [grab(), grab(ago=900), grab(indexer="Other"), grab(title="Something.Else")]
	(rep,) = repeat_grabs(grabs, 2)
	assert rep["count"] == 2 and rep["title"] == REL and rep["indexer"] == "NZBFinder (Prowlarr)"


def test_case_and_spacing_dont_split_a_release():
	assert repeat_grabs([grab(), grab(title=REL.lower() + " ")], 2)[0]["count"] == 2


def test_queue_match():
	q = [queued(1, "Other"), queued(2)]
	assert queued_release(q, "NZBFinder (Prowlarr)", REL)["id"] == 2
	assert queued_release(q, "Different indexer", REL) is None
	assert queued_release(q, "", REL)["id"] == 2


def test_iso_dates():
	assert iso_ts("1970-01-01T00:01:00Z") == 60
	assert iso_ts(None) is None and iso_ts("nonsense") is None


# ---------- reading Sonarr ----------


async def test_grabs_reads_grabbed_history_until_the_window_ends():
	def handler(req: httpx.Request) -> httpx.Response:
		assert req.url.path == "/api/v3/history" and req.url.params["eventType"] == "1"
		recs = [
			{"sourceTitle": REL, "date": "2026-11-11T18:00:00Z", "data": {"indexer": "NZBFinder"}},
			{"sourceTitle": "old", "date": "2026-11-01T18:00:00Z", "data": {}},
		]
		return httpx.Response(200, json={"records": recs})

	c = ArrClient("tv", "http://sonarr", "k")
	c.http = httpx.AsyncClient(base_url="http://sonarr", transport=httpx.MockTransport(handler))
	got = await c.grabs(iso_ts("2026-11-10T18:00:00Z"))
	assert got == [{"title": REL, "indexer": "NZBFinder", "ts": iso_ts("2026-11-11T18:00:00Z")}]


async def test_remove_queued_blocklists_and_removes_from_nzbget():
	seen = {}

	def handler(req: httpx.Request) -> httpx.Response:
		seen.update(method=req.method, path=req.url.path, params=dict(req.url.params))
		return httpx.Response(200)

	c = ArrClient("tv", "http://sonarr", "k")
	c.http = httpx.AsyncClient(base_url="http://sonarr", transport=httpx.MockTransport(handler))
	await c.remove_queued(7, blocklist=True)
	assert seen["method"] == "DELETE" and seen["path"] == "/api/v3/queue/7"
	assert seen["params"]["blocklist"] == "true" and seen["params"]["removeFromClient"] == "true"


# ---------- the gateway action and the guard ----------


class FakeArr:
	def __init__(self, grabs, queue):
		self._grabs, self.queue, self.removed = grabs, queue, []

	async def grabs(self, since):
		return [g for g in self._grabs if g["ts"] >= since]

	async def queue_items(self):
		return list(self.queue)

	async def remove_queued(self, qid, blocklist):
		self.removed.append((qid, blocklist))
		self.queue = [q for q in self.queue if q["id"] != qid]

	async def close(self):
		pass


@pytest.fixture
def sonarr(app, monkeypatch):
	set_cfg(app, "general", demo_mode=False)
	set_cfg(app, "graph", enabled=True)
	app.vault.set("sonarr_api_key", "k", actor="test")
	fake = FakeArr([grab(), grab(ago=1800), grab(ago=3600)], [queued()])
	monkeypatch.setattr(media, "client_for", lambda _app, kind: fake)
	monkeypatch.setattr(grabguard, "client_for", lambda _app, kind: fake)
	return fake


@pytest.fixture
def gw(app):
	return Gateway(app, mailer=FakeMailer())


async def test_gateway_checks_the_app_before_removing(app, gw, sonarr):
	args = {"kind": "tv", "title": REL, "indexer": "NZBFinder (Prowlarr)", "why": "repeat"}
	sonarr._grabs = sonarr._grabs[:1]  # grabbed once: nothing repeats
	res = await gw.call(WATCHDOG, "stop_repeat_download", args)
	assert res.status == "denied" and "under the limit" in res.message and not sonarr.removed

	sonarr._grabs = [grab(), grab(ago=1800)]
	res = await gw.call(WATCHDOG, "stop_repeat_download", args)
	assert res.status == "executed", res.message
	assert sonarr.removed == [(7, True)]

	res = await gw.call(WATCHDOG, "stop_repeat_download", args)
	assert res.status == "denied" and "isn't in the queue" in res.message


async def test_stuck_downloads_must_have_waited(app, gw, sonarr):
	args = {"kind": "tv", "title": REL, "indexer": "", "why": "stuck"}
	sonarr.queue = [queued(state="downloadClientUnavailable", ago=600)]
	res = await gw.call(WATCHDOG, "stop_repeat_download", args)
	assert res.status == "denied" and "only waited 10 minutes" in res.message
	sonarr.queue = [queued(state="downloadClientUnavailable", ago=7200)]
	res = await gw.call(WATCHDOG, "stop_repeat_download", args)
	assert res.status == "executed" and sonarr.removed == [(7, False)]  # not blocklisted


async def test_guard_stops_a_repeat_and_emails_once(app, gw, sonarr):
	guard = GrabGuard(app, gw)
	await guard.check()
	assert sonarr.removed == [(7, True)]
	((subject, html),) = gw.mailer.sent
	assert "Repeating downloads: stopped 1" in subject
	assert "grabbed 3 times" in html and "blocklisted" in html
	assert 'href="http://sonarr:8989"' in html  # Sonarr link

	await guard.check()  # same count: already handled, no second email
	assert len(gw.mailer.sent) == 1


async def test_already_gone_is_reported_not_stopped(app, gw, sonarr):
	sonarr.queue = []
	await GrabGuard(app, gw).check()
	assert not sonarr.removed
	((subject, html),) = gw.mailer.sent
	assert "Repeating downloads found" in subject
	assert "already out of the queue" in html


async def test_stuck_download_is_dropped(app, gw, sonarr):
	sonarr._grabs = []
	sonarr.queue = [queued(state="downloadClientUnavailable", ago=7200)]
	await GrabGuard(app, gw).check()
	assert sonarr.removed == [(7, False)]
	assert "Search for these once NZBGet is fixed" in gw.mailer.sent[0][1]


async def test_a_refused_stop_opens_a_notice(app, gw, sonarr):
	set_cfg(app, "gateway", download_fix_mode="off")
	await GrabGuard(app, gw).check()
	assert not sonarr.removed
	(req,) = app.store.requests()
	assert req["title"] == "Repeating downloads need you" and req["action"] is None
	assert "switched off" in req["detail"]["text"]


async def test_off_and_demo_do_nothing(app, gw, sonarr):
	set_cfg(app, "media", grab_guard_enabled=False)
	await GrabGuard(app, gw).check()
	set_cfg(app, "media", grab_guard_enabled=True)
	set_cfg(app, "general", demo_mode=True)
	await GrabGuard(app, gw).check()
	assert not sonarr.removed and not gw.mailer.sent


# ---------- the guard's own status ----------


async def test_each_check_is_recorded_as_a_source(app, gw, sonarr):
	from cybernet.snapshot import build

	sonarr._grabs = [grab()]
	await GrabGuard(app, gw).check()
	w = build(app)["watchers"]["grab_guard"]
	assert w["ok"] and w["fresh"]
	assert w["summary"] == "Sonarr: 1 grabs in 24 h, 0 repeated, 0 waiting on the download client"


async def test_an_unreadable_app_marks_the_guard_stale(app, gw, sonarr, monkeypatch):
	from cybernet.snapshot import build

	async def broken(since):
		raise httpx.ConnectError("refused")

	monkeypatch.setattr(sonarr, "grabs", broken)
	await GrabGuard(app, gw).check()
	w = build(app)["watchers"]["grab_guard"]
	assert not w["fresh"] and w["error"] == "Sonarr: ConnectError: refused"
	assert not any("guard" in r for r in build(app)["mood_reasons"])  # not an orb matter


def test_guard_switched_off_shows_off(app):
	from cybernet.snapshot import build

	set_cfg(app, "media", grab_guard_enabled=False)
	assert build(app)["watchers"]["grab_guard"]["error"] == "disabled"


# ---------- Prowlarr: rejected NZBs Sonarr never records ----------


class FakeProwlarr:
	def __init__(self, grabs, enabled=True):
		self._grabs, self.enabled, self.switched = grabs, enabled, []

	async def grabs(self, since):
		return [g for g in self._grabs if g["ts"] >= since]

	async def indexer(self, indexer_id):
		return {"id": indexer_id, "name": "NZBFinder", "enable": self.enabled}

	async def set_indexer_enabled(self, indexer_id, enabled):
		self.switched.append((indexer_id, enabled))
		self.enabled = enabled

	async def close(self):
		pass


def pgrab(title=REL, ago=600, indexer="NZBFinder", iid=2):
	return {
		"indexer_id": iid,
		"indexer": indexer,
		"title": title,
		"source": "Sonarr",
		"ts": NOW - ago,
	}


@pytest.fixture
def px(app, monkeypatch, sonarr):
	from cybernet.collectors import prowlarr

	sonarr._grabs, sonarr.queue = [], []  # Sonarr recorded nothing: NZBGet refused them
	app.vault.set("prowlarr_api_key", "k", actor="test")
	fake = FakeProwlarr([pgrab(), pgrab(ago=900), pgrab(title="Other", ago=60)])
	monkeypatch.setattr(prowlarr, "client_for", lambda _app: fake)
	return fake


async def test_the_same_nzb_twice_switches_the_indexer_off(app, gw, px):
	await GrabGuard(app, gw).check()
	assert px.switched == [(2, False)]
	((subject, html),) = gw.mailer.sent
	assert "switched off 1 indexer" in subject
	assert "NZBFinder: 1 NZB(s) downloaded again by Sonarr" in html and "x2" in html
	assert "Prowlarr → Indexers" in html and 'href="http://prowlarr:9696"' in html
	await GrabGuard(app, gw).check()  # handled at this count: no second email
	assert len(gw.mailer.sent) == 1
	assert (
		"Prowlarr: 3 downloads in 24 h, 1 repeated"
		in app.store.source("grab_guard")["data"]["summary"]
	)


async def test_gateway_rechecks_prowlarr(app, gw, px):
	px._grabs = [pgrab()]
	res = await gw.call(WATCHDOG, "pause_indexer", {"indexer_id": 2, "title": REL})
	assert res.status == "denied" and "under the limit" in res.message and not px.switched
	px.enabled = False
	px._grabs = [pgrab(), pgrab(ago=900)]
	res = await gw.call(WATCHDOG, "pause_indexer", {"indexer_id": 2, "title": REL})
	assert res.status == "denied" and "already switched off" in res.message


async def test_already_off_is_reported_not_escalated(app, gw, px):
	px.enabled = False
	await GrabGuard(app, gw).check()
	assert not px.switched and not app.store.requests()
	assert "already switched off" in gw.mailer.sent[0][1]


async def test_one_download_each_is_fine(app, gw, px):
	px._grabs = [pgrab(), pgrab(title="Other")]
	await GrabGuard(app, gw).check()
	assert not px.switched and not gw.mailer.sent


async def test_prowlarr_client_reads_grabs_and_switches_an_indexer_off():
	from cybernet.collectors.prowlarr import ProwlarrClient

	put = {}

	def handler(req: httpx.Request) -> httpx.Response:
		if req.url.path == "/api/v1/indexer":
			return httpx.Response(200, json=[{"id": 2, "name": "NZBFinder"}])
		if req.url.path == "/api/v1/history":
			assert req.url.params["eventType"] == "1"
			recs = [
				{
					"indexerId": 2,
					"date": "2026-11-11T07:36:04Z",
					"data": {"grabTitle": REL, "source": "Sonarr"},
				},
				{"indexerId": 2, "date": "2026-10-01T00:00:00Z", "data": {"grabTitle": "old"}},
			]
			return httpx.Response(200, json={"records": recs})
		if req.url.path == "/api/v1/indexer/2" and req.method == "GET":
			return httpx.Response(
				200, json={"id": 2, "name": "NZBFinder", "enable": True, "fields": []}
			)
		if req.url.path == "/api/v1/indexer/2" and req.method == "PUT":
			put.update(json.loads(req.content))
			return httpx.Response(202, json={})
		return httpx.Response(404)

	c = ProwlarrClient("http://prowlarr", "k")
	c.http = httpx.AsyncClient(base_url="http://prowlarr", transport=httpx.MockTransport(handler))
	got = await c.grabs(iso_ts("2026-11-10T08:00:00Z"))
	assert got == [
		{
			"indexer_id": 2,
			"indexer": "NZBFinder",
			"title": REL,
			"source": "Sonarr",
			"ts": iso_ts("2026-11-11T07:36:04Z"),
		}
	]
	await c.set_indexer_enabled(2, False)
	assert put["enable"] is False and put["fields"] == []  # the rest of the indexer is sent back
