"""Reolink overnight capture: window math, classification, and the event path."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from cybernet import spend
from cybernet.collectors.reolink import (
	ReolinkCollector,
	classify,
	covered,
	in_window,
	night_of,
	preflight_problems,
)

from .conftest import set_cfg


def at(h: int, m: int = 0, day: int = 9) -> datetime:
	return datetime(2026, 11, day, h, m)


@pytest.mark.parametrize(
	"t,expected",
	[
		(at(21, 59), False),
		(at(22, 0), True),
		(at(23, 30), True),
		(at(0, 0), True),
		(at(6, 59), True),
		(at(7, 0), False),
		(at(12, 0), False),
	],
)
def test_in_window_wraps_midnight(t, expected):
	assert in_window(t, "22:00", "07:00") is expected


def test_in_window_same_day():
	assert in_window(at(10), "09:00", "17:00")
	assert not in_window(at(18), "09:00", "17:00")


def test_night_of():
	assert night_of(at(23, 0, day=8), "07:00") == "2026-11-08"
	assert night_of(at(2, 0, day=9), "07:00") == "2026-11-08"  # after midnight: still last night


class FakeHost:
	"""Just enough of reolink_aio.Host for the event path."""

	def __init__(self, ai: dict[int, set[str]], motion: set[int], active: dict[int, set[str]]):
		self._ai, self._motion, self._active = ai, motion, active
		self.snaps = 0

	def ai_supported(self, ch, t=None):
		return bool(self._ai.get(ch)) if t is None else t in self._ai.get(ch, set())

	def ai_detected(self, ch, t):
		return t in self._active.get(ch, set())

	def motion_detected(self, ch):
		return ch in self._motion

	def camera_name(self, ch):
		return f"cam{ch}"

	async def get_snapshot(self, ch):
		self.snaps += 1
		return b"\xff\xd8jpeg"


AI = {"people", "vehicle", "dog_cat"}


def test_classify_ai_camera_needs_an_ai_hit():
	h = FakeHost(ai={6: AI}, motion={6}, active={})
	assert classify(h, 6, list(AI)) is None  # motion alone on an AI camera doesn't count
	h._active = {6: {"people"}}
	assert classify(h, 6, list(AI)) == (["people"], "pending")  # the gate confirms it


def test_classify_plain_camera_is_pending():
	h = FakeHost(ai={}, motion={1}, active={})
	assert classify(h, 1, list(AI)) == (["motion"], "pending")
	assert classify(h, 2, list(AI)) is None


@pytest.fixture
def collector(app, monkeypatch):
	set_cfg(app, "reolink", enabled=True, cooldown_seconds=60)
	c = ReolinkCollector(app)
	c.host = FakeHost(ai={6: AI}, motion={1}, active={6: {"people"}})
	monkeypatch.setattr(c, "local_now", lambda: at(2, 15))
	return c


async def test_event_saves_snapshot_and_row(collector, app):
	row = await collector.on_event(6)
	assert row["status"] == "kept" and row["night"] == "2026-11-08"
	assert (app.settings.data_dir / row["path"]).read_bytes().startswith(b"\xff\xd8")
	assert collector.count("2026-11-08", "kept") == 1


async def test_cooldown_per_camera(collector):
	assert await collector.on_event(6)
	assert await collector.on_event(6) is None  # same camera, inside cooldown
	assert await collector.on_event(1)  # another camera is independent
	assert collector.host.snaps == 2


async def test_outside_window_ignored(collector, monkeypatch):
	monkeypatch.setattr(collector, "local_now", lambda: at(12, 0))
	assert await collector.on_event(6) is None
	assert collector.host.snaps == 0


def test_disabled_without_password(app):
	set_cfg(app, "reolink", enabled=True)
	assert not ReolinkCollector(app).enabled
	app.vault.set("reolink_password", "x", actor="test")
	assert ReolinkCollector(app).enabled


class FakeDetector:
	"""Stands in for the motion-gated detector; records what it was compared against."""

	def __init__(self, labels):
		self.out = labels
		self.refs = []

	def labels(self, jpg):
		if isinstance(self.out, Exception):
			raise self.out
		return self.out

	def check(self, jpg, ref, **gate):
		self.refs.append(ref)
		self.gate = gate
		return self.labels(jpg)

	def reference(self, jpg, ts):
		return SimpleNamespace(ts=ts, jpg=jpg)


async def test_plain_motion_kept_when_detector_sees_a_person(collector, app, monkeypatch):
	fake = FakeDetector({"person": 0.8})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	row = await collector.on_event(1)
	assert row["status"] == "kept"
	assert app.store.one("SELECT labels FROM overnight_events")["labels"] == '{"person": 0.8}'


async def test_plain_motion_dropped_when_nothing_found(collector, monkeypatch):
	fake = FakeDetector({})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	assert (await collector.on_event(1))["status"] == "dropped"


async def test_detector_failure_stays_pending_then_rechecks(collector, monkeypatch):
	fake = FakeDetector(RuntimeError("no model"))
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	assert (await collector.on_event(1))["status"] == "pending"
	fake.out = {"vehicle": 0.7}
	await collector.recheck_pending()
	assert collector.count("2026-11-08", "kept") == 1


async def test_ai_call_confirmed_by_the_gate_is_kept(collector, app, monkeypatch):
	fake = FakeDetector({"person": 0.82, "vehicle": 0.6})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	row = await collector.on_event(6)  # camera 6's AI says people
	assert row["status"] == "kept"
	# Only what the camera called survives: our 'vehicle' isn't confirmation of 'people'.
	assert app.store.one("SELECT labels FROM overnight_events")["labels"] == '{"person": 0.82}'


async def test_ai_call_the_gate_does_not_confirm_is_dropped(collector, monkeypatch):
	fake = FakeDetector({"vehicle": 0.9})  # e.g. only the parked truck, or nothing moving
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	assert (await collector.on_event(6))["status"] == "dropped"


async def test_trusted_animal_call_kept_even_when_detector_sees_nothing(
	collector, app, monkeypatch
):
	"""Draco at night: the 820A says dog_cat, YOLOX-nano can't see him on IR. Keep it."""
	fake = FakeDetector({})  # the gate would have dropped this
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	collector.host._active = {6: {"dog_cat"}}
	row = await collector.on_event(6)
	assert row["status"] == "kept"
	assert fake.refs == []  # the gate never ran
	# Empty labels: the report says "animal (camera)", not a made-up local score.
	assert app.store.one("SELECT labels FROM overnight_events")["labels"] == "{}"


async def test_untrusted_types_still_gated_when_trust_is_cleared(collector, app, monkeypatch):
	set_cfg(app, "reolink", ai_trusted=[])  # console can switch trust off
	fake = FakeDetector({})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	collector.host._active = {6: {"dog_cat"}}
	assert (await collector.on_event(6))["status"] == "dropped"


async def test_ai_call_kept_when_our_detector_is_broken(collector, monkeypatch):
	fake = FakeDetector(RuntimeError("no model"))
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	assert (await collector.on_event(6))["status"] == "kept"  # never lose a camera's person


async def test_gate_uses_the_cameras_reference_and_console_settings(collector, app, monkeypatch):
	set_cfg(app, "reolink", motion_min_overlap=0.5, motion_whole_frame=0.7)
	fake = FakeDetector({"person": 0.9})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	collector._refs[1] = ref = SimpleNamespace(ts=0)
	await collector.on_event(1)
	assert fake.refs == [ref] and fake.gate == {"min_overlap": 0.5, "whole_frame": 0.7}


class RefHost(FakeHost):
	channels = [1, 2, 3]

	def camera_online(self, ch):
		return ch != 3


async def test_references_taken_for_quiet_online_cameras(collector, monkeypatch):
	fake = FakeDetector({})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	collector.host = RefHost(ai={}, motion={2}, active={})  # 2 is firing, 3 offline
	await collector.refresh_references()
	assert set(collector._refs) == {1}
	await collector.refresh_references()
	assert collector.host.snaps == 1  # fresh reference: not retaken every poll


async def test_references_stale_retaken_and_cleared_after_the_window(collector, app, monkeypatch):
	fake = FakeDetector({})
	monkeypatch.setattr(ReolinkCollector, "detector", property(lambda self: fake))
	collector.host = RefHost(ai={}, motion=set(), active={})
	collector._refs[1] = SimpleNamespace(ts=0)  # ancient
	collector._last_snap[2] = __import__("time").time()  # camera 2 just fired: wait
	await collector.refresh_references()
	assert collector._refs[1].ts > 0 and 2 not in collector._refs
	monkeypatch.setattr(collector, "local_now", lambda: at(12, 0))
	await collector.refresh_references()
	assert collector._refs == {}


def test_detector_on_real_model():
	"""End-to-end on the shipped model, when it's present (Docker image / dev download)."""
	import os
	from pathlib import Path

	from cybernet.overnight.detect import Detector

	model = Path(os.environ.get("YOLOX_MODEL", "/opt/models/yolox_nano.onnx"))
	if not model.is_file():
		pytest.skip("model not installed")
	from io import BytesIO

	from PIL import Image

	buf = BytesIO()
	Image.new("RGB", (640, 360), (20, 20, 25)).save(buf, "JPEG")
	assert Detector(model).labels(buf.getvalue()) == {}  # an empty night sky finds nothing


# ---------- step 3: recording check and preflight ----------


def test_covered_with_slack():
	clips = [(at(1, 0), at(1, 2))]
	assert covered(at(1, 1), clips)
	assert covered(at(1, 2, day=9).replace(second=50), clips)  # 50 s past the end: slack
	assert not covered(at(1, 10), clips)
	assert not covered(at(1, 1), [])


class CheckHost(FakeHost):
	def __init__(self, clips=None, disks=(True,), offline=(), events=True):
		super().__init__(ai={}, motion=set(), active={})
		self.clips, self.disks, self.offline = clips or {}, list(disks), set(offline)
		self.channels = [1, 6]
		self.hdd_list = self.disks
		self.baichuan = SimpleNamespace(events_active=events)
		self.searches = []

	def hdd_available(self, i):
		return self.disks[i]

	def camera_online(self, ch):
		return ch not in self.offline

	async def request_vod_files(self, ch, start, end, stream=None):
		self.searches.append((ch, start, end))
		files = [SimpleNamespace(start_time=s, end_time=e) for s, e in self.clips.get(ch, [])]
		return [], files


def add_kept(app, ch, t: datetime):
	ts = t.replace(tzinfo=spend.tz(app)).timestamp()
	app.store.execute(
		"INSERT INTO overnight_events (ts, night, channel, camera, trigger, status, path)"
		" VALUES (?, '2026-11-08', ?, 'cam', '[]', 'kept', 'x.jpg')",
		(ts, ch),
	)


async def test_verify_marks_recorded_and_missing(collector, app):
	collector.host = CheckHost(clips={6: [(at(2, 14), at(2, 16))]})
	add_kept(app, 6, at(2, 15))  # inside the clip
	add_kept(app, 6, at(4, 0))  # no clip at all
	assert await collector.verify_recordings("2026-11-08") == {"recorded": 1, "missing": 1}
	got = [
		r["recorded"] for r in app.store.query("SELECT recorded FROM overnight_events ORDER BY id")
	]
	assert got == [1, 0]
	ch, start, end = collector.host.searches[0]  # one search per camera, whole window
	assert (start, end) == (at(22, 0, day=8), at(7, 0, day=9))


async def test_verify_search_failure_leaves_unchecked(collector, app):
	collector.host = CheckHost()

	async def boom(*a, **k):
		raise RuntimeError("nvr busy")

	collector.host.request_vod_files = boom
	add_kept(app, 6, at(2, 15))
	assert await collector.verify_recordings("2026-11-08") == {"recorded": 0, "missing": 0}
	assert app.store.one("SELECT recorded FROM overnight_events")["recorded"] is None


def test_preflight_problems():
	assert preflight_problems(CheckHost()) == []
	probs = preflight_problems(CheckHost(disks=(False,), offline={1}, events=False))
	assert len(probs) == 3 and "cam1 is offline" in probs
	assert preflight_problems(CheckHost(disks=())) == ["NVR reports no hard drive"]


def test_preflight_opens_one_request(collector, app):
	collector.host = CheckHost(offline={6})
	assert collector.preflight() == ["cam6 is offline"]
	collector.preflight()  # deduped while the first is pending
	reqs = app.store.requests()
	assert len(reqs) == 1 and reqs[0]["kind"] == "cameras"


async def test_scheduled_checks_run_once_a_day(collector, app, monkeypatch):
	collector.host = CheckHost()
	calls = []

	async def fake_verify(night):
		calls.append(night)
		return {}

	monkeypatch.setattr(collector, "verify_recordings", fake_verify)
	monkeypatch.setattr(collector, "local_now", lambda: at(7, 1))
	await collector.scheduled_checks()
	await collector.scheduled_checks()
	assert calls == ["2026-11-08"]
