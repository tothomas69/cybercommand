"""Reolink NVR: overnight snapshots for Scribe's daily report.

How it works:
  * One long-lived login to the NVR (reolink_aio), with Baichuan TCP push events
    (port 9000) subscribed. The poll loop (`collect`) only keeps that alive and
    reports camera/HDD health; the real work happens in the push callback.
  * When a camera fires inside the night window (default 22:00-07:00), the
    snapshot is saved as `pending`, then our own detector (overnight/detect.py,
    YOLOX-nano) keeps or drops it through a motion gate: an object counts only if
    it moved since that camera's reference frame, so the parked truck never does.
      - AI camera (RLC-820A): the camera's Person/Vehicle call must be confirmed
        by the gate (same kind of object, moving). Types in `ai_trusted` (default:
        Animal, which the camera always gets right) are kept on the camera's word.
        If our detector is broken, the camera's call is kept rather than lose a
        real person.
      - Plain-motion camera: the gate alone decides; bugs and headlights drop out.
    Dropped photos are kept a few days for tuning.
  * Reference frames: one quiet snapshot per camera, taken from the poll loop when
    the window opens and retaken every reference_minutes while nothing is firing.
  * One snapshot per camera per cooldown. Files live in data/overnight/<night>/,
    one row per snapshot in the `overnight_events` table.
  * Checks, run from the poll loop (so they need no scheduler of their own):
      - window end (07:00): every kept photo is matched against the NVR's own
        clip list; `recorded` = 1/0. The report flags 0 as "NVR did NOT record".
      - preflight (21:55): HDD mounted, cameras online, push events live.
        Any failure opens a request for the owner before the night starts.

Read-only by design: this module never changes an NVR setting. Recording is the
NVR's own job (its Alarm schedule), so a crash here can't stop footage being saved.
"""

import asyncio
import contextlib
import functools
import json
import logging
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import spend
from ..core import App
from ..overnight.detect import Detector, Reference
from .base import Collector

log = logging.getLogger(__name__)

# Baichuan command id for Motion/AI/Visitor events (reolink_aio dispatches by cmd id).
EVENT_CMD_ID = 33
# A clip "covers" a photo if the photo falls inside it, give or take this much
# (NVR pre-record, clock skew between this host and the NVR).
CLIP_SLACK = timedelta(seconds=60)
PREFLIGHT_TIME = "21:55"
# NVR AI type names (reolink_aio) -> our detector's labels, to confirm the camera's call.
AI_LABEL = {"people": "person", "vehicle": "vehicle", "dog_cat": "animal"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS overnight_events (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	ts REAL NOT NULL,            -- epoch seconds the snapshot was taken
	night TEXT NOT NULL,         -- YYYY-MM-DD of the evening the window opened
	channel INTEGER NOT NULL,
	camera TEXT NOT NULL,
	trigger TEXT NOT NULL,       -- JSON list: NVR AI types, or ["motion"]
	status TEXT NOT NULL,        -- kept | pending (needs our detector) | dropped
	labels TEXT,                 -- JSON {label: confidence} from our detector
	recorded INTEGER,            -- 1/0 once checked against the NVR clip list (step 3)
	path TEXT NOT NULL           -- snapshot file, relative to data_dir
);
CREATE INDEX IF NOT EXISTS overnight_events_night ON overnight_events (night);
"""


# ---------- pure helpers (tested directly) ----------


def _minutes(hhmm: str) -> int:
	h, m = hhmm.split(":")
	return int(h) * 60 + int(m)


def _naive(t: datetime, tz: Any) -> datetime:
	"""Clip times carry the NVR's own timezone (or none); compare as naive household time."""
	return t.astimezone(tz).replace(tzinfo=None) if t.tzinfo else t


def in_window(t: datetime, start: str, end: str) -> bool:
	"""Is local time `t` inside [start, end)? Handles windows that wrap midnight."""
	now, s, e = t.hour * 60 + t.minute, _minutes(start), _minutes(end)
	if s <= e:
		return s <= now < e
	return now >= s or now < e  # e.g. 22:00-07:00


def night_of(t: datetime, end: str) -> str:
	"""The evening a night belongs to: 02:00 on the 9th is the night of the 8th."""
	d: date = t.date()
	if t.hour * 60 + t.minute < _minutes(end):
		d -= timedelta(days=1)
	return d.isoformat()


def covered(ts: datetime, clips: list[tuple[datetime, datetime]]) -> bool:
	"""Does any NVR clip span this photo's time (with slack)?"""
	return any(start - CLIP_SLACK <= ts <= end + CLIP_SLACK for start, end in clips)


def preflight_problems(h: Any) -> list[str]:
	"""Human-readable reasons tonight's recording or capture may fail. Empty = ready."""
	problems = []
	disks = range(len(h.hdd_list))
	if not disks:
		problems.append("NVR reports no hard drive")
	problems += [
		f"hard drive {i} is not mounted/formatted" for i in disks if not h.hdd_available(i)
	]
	problems += [f"{h.camera_name(ch)} is offline" for ch in h.channels if not h.camera_online(ch)]
	if not h.baichuan.events_active:
		problems.append("push events are not active, so no overnight photos will be taken")
	return problems


def classify(host: Any, ch: int, ai_types: list[str]) -> tuple[list[str], str] | None:
	"""What fired on this channel right now, and how to treat it.

	Returns (trigger, status) or None when nothing we care about is active.
	AI cameras: only the configured AI types count. Other cameras: plain motion.
	Either way the photo is `pending` until our motion gate has looked.
	"""
	if host.ai_supported(ch):
		hits = [t for t in ai_types if host.ai_supported(ch, t) and host.ai_detected(ch, t)]
		return (hits, "pending") if hits else None
	if host.motion_detected(ch):
		return (["motion"], "pending")
	return None


# ---------- collector ----------


def is_auth_failure(exc: BaseException | None) -> bool:
	"""True only when the NVR rejected the user/password (reolink_aio's
	CredentialsInvalidError, anywhere in the cause chain). Timeouts, refused
	connections and API hiccups are not credential problems."""
	seen = 0
	while exc is not None and seen < 10:
		if type(exc).__name__ == "CredentialsInvalidError":
			return True
		exc, seen = exc.__cause__ or exc.__context__, seen + 1
	return False


class ReolinkCollector(Collector):
	name = "reolink"

	def __init__(self, app: App):
		super().__init__(app)
		self.host: Any = None  # reolink_aio Host, created on first collect
		# Last credential verdict from the live login: {"ok", "ts", "error"}. Only a good
		# poll or a real auth rejection set it; a timeout leaves it as it was.
		self.login: dict[str, Any] | None = None
		self._last_snap: dict[int, float] = {}  # channel -> epoch of last snapshot
		self._tasks: set[asyncio.Task] = set()  # keep event tasks referenced until done
		self._detector: Detector | None = None
		# channel -> quiet frame the motion gate compares against (this night only).
		self._refs: dict[int, Reference] = {}
		# The console Test polls too; one poll at a time, or two could each log in.
		self._poll_lock = asyncio.Lock()
		for stmt in filter(str.strip, SCHEMA.split(";")):
			app.store.execute(stmt)

	@property
	def cfg(self):
		return self.app.config.reolink

	@property
	def interval(self) -> int:
		return self.cfg.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.cfg.enabled and bool(self.app.vault.get("reolink_password"))

	@property
	def snap_root(self) -> Path:
		return self.app.settings.data_dir / "overnight"

	@property
	def detector(self) -> Detector:
		"""Rebuilt when the model path or threshold changes in the console."""
		c = self.cfg
		d = self._detector
		per_label = {"person": c.person_threshold}
		if (
			d is None
			or d.model_path != Path(c.detector_model)
			or d.threshold != c.detect_threshold
			or d.thresholds["person"] != c.person_threshold
		):
			d = self._detector = Detector(Path(c.detector_model), c.detect_threshold, per_label)
		return d

	def local_now(self) -> datetime:
		return datetime.now(spend.tz(self.app))

	# ----- connection -----

	async def _connect(self) -> None:
		from reolink_aio.api import Host  # imported lazily: only needed when enabled

		host = Host(
			self.cfg.host,
			self.cfg.username,
			self.app.vault.get("reolink_password") or "",
			use_https=True,
		)
		await host.get_host_data()  # login + capabilities + channel list
		for ch in host.channels:
			# reolink_aio calls these with no arguments, so bind the channel in.
			host.baichuan.register_callback(
				f"cybernet-{ch}", functools.partial(self._on_push, ch), EVENT_CMD_ID, ch
			)
		await host.baichuan.subscribe_events()
		self.host = host
		log.info("reolink: connected to %s, %d channels", host.nvr_name, len(host.channels))

	async def _disconnect(self) -> None:
		host, self.host = self.host, None
		if host is not None:
			with contextlib.suppress(Exception):
				await host.baichuan.unsubscribe_events()
			with contextlib.suppress(Exception):
				await host.logout()

	async def collect(self) -> dict:
		"""Keep the event subscription alive and report health for the HUD/report."""
		async with self._poll_lock:
			return await self._collect()

	async def _collect(self) -> dict:
		try:
			if self.host is None:
				await self._connect()
			else:
				await self.host.baichuan.check_subscribe_events()  # renews if it lapsed
			await self.host.get_states()  # HDD info, online state
		except Exception as exc:
			if is_auth_failure(exc):
				self.login = {"ok": False, "ts": time.time(), "error": str(exc)[:300]}
			await self._disconnect()  # a fresh login next poll
			raise
		self.login = {"ok": True, "ts": time.time(), "error": None}
		await self.recheck_pending()
		await self.refresh_references()
		await self.scheduled_checks()
		self.prune()
		h = self.host
		night = night_of(self.local_now(), self.cfg.window_end)
		return {
			"nvr": h.nvr_name,
			"events_active": bool(h.baichuan.events_active),
			"hdd": [
				{"available": h.hdd_available(i), "used_pct": h.hdd_storage(i)}
				for i in range(len(h.hdd_list))
			],
			"cameras": [
				{
					"channel": ch,
					"name": h.camera_name(ch),
					"online": h.camera_online(ch),
					"ai": h.ai_supported(ch),
				}
				for ch in h.channels
			],
			"night": night,
			"kept": self.count(night, "kept"),
			"pending": self.count(night, "pending"),
			"dropped": self.count(night, "dropped"),
		}

	# ----- events -----

	def _on_push(self, ch: int) -> None:
		"""Sync callback from reolink_aio; hand off to the event loop."""
		task = asyncio.get_running_loop().create_task(self.on_event(ch))
		self._tasks.add(task)
		task.add_done_callback(self._tasks.discard)

	async def on_event(self, ch: int) -> dict | None:
		"""Take and file a snapshot if this event counts. Returns the row, for tests."""
		now = self.local_now()
		if not in_window(now, self.cfg.window_start, self.cfg.window_end):
			return None
		hit = classify(self.host, ch, self.cfg.ai_types)
		if hit is None:
			return None
		if time.time() - self._last_snap.get(ch, 0) < self.cfg.cooldown_seconds:
			return None
		self._last_snap[ch] = time.time()  # set before the await so bursts don't double up

		trigger, status = hit
		try:
			jpg = await self.host.get_snapshot(ch)  # main-stream JPEG
		except Exception as exc:  # noqa: BLE001 - a missed photo must not kill the listener
			log.warning("reolink: snapshot ch%s failed: %s", ch, exc)
			return None
		if not jpg:
			return None

		night = night_of(now, self.cfg.window_end)
		rel = Path("overnight") / night / f"ch{ch:02d}_{now:%H%M%S}.jpg"
		path = self.app.settings.data_dir / rel
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_bytes(jpg)
		row = {
			"ts": time.time(),
			"night": night,
			"channel": ch,
			"camera": self.host.camera_name(ch),
			"trigger": json.dumps(trigger),
			"status": status,
			"path": str(rel),
		}
		cur = self.app.store.execute(
			"INSERT INTO overnight_events (ts, night, channel, camera, trigger, status, path)"
			" VALUES (:ts, :night, :channel, :camera, :trigger, :status, :path)",
			row,
		)
		row["id"] = cur.lastrowid
		if status == "pending":
			ai = trigger if trigger != ["motion"] else None
			row["status"] = await self.check(row["id"], path, ch, ai)
		log.info("reolink: %s on %s (%s)", ",".join(trigger), row["camera"], row["status"])
		self.app.bus.publish("overnight", channel=ch, camera=row["camera"], status=row["status"])
		return row

	async def check(
		self, row_id: int, path: Path, ch: int | None = None, ai: list[str] | None = None
	) -> str:
		"""Run the motion gate on a snapshot: kept, dropped, or still pending.

		ch: whose reference frame to compare against (None = no gate, e.g. a late
		recheck where tonight's reference may not match). ai: the camera's own AI
		call, which only counts where the gate confirms the same kind of object.
		"""
		c = self.cfg
		# Trusted camera calls (default: animals) skip the gate entirely: the camera
		# already gets these right, and our detector can only veto them by mistake.
		# Labels stay empty so the report reads "animal (camera)", not a fake local score.
		if any(t in c.ai_trusted for t in (ai or [])):
			self.app.store.execute(
				"UPDATE overnight_events SET status = 'kept', labels = '{}' WHERE id = ?",
				(row_id,),
			)
			return "kept"
		ref = self._refs.get(ch) if ch is not None else None
		try:
			# CPU-bound (~30 ms), so off the event loop.
			labels = await asyncio.to_thread(
				lambda: self.detector.check(
					path.read_bytes(),
					ref,
					min_overlap=c.motion_min_overlap,
					whole_frame=c.motion_whole_frame,
				)
			)
		except Exception as exc:  # noqa: BLE001 - model missing/corrupt
			log.warning("reolink: detector failed on %s: %s", path.name, exc)
			if ai:
				# The camera saw it and we can't check: keep it rather than lose a person.
				self.app.store.execute(
					"UPDATE overnight_events SET status = 'kept' WHERE id = ?", (row_id,)
				)
				return "kept"
			return "pending"
		if ai:
			wanted = {AI_LABEL.get(t, t) for t in ai}
			labels = {k: v for k, v in labels.items() if k in wanted}
		status = "kept" if labels else "dropped"
		self.app.store.execute(
			"UPDATE overnight_events SET status = ?, labels = ? WHERE id = ?",
			(status, json.dumps(labels), row_id),
		)
		return status

	async def recheck_pending(self, limit: int = 20) -> None:
		"""Retry rows left pending (detector was down, or we restarted mid-check)."""
		rows = self.app.store.query(
			"SELECT id, path FROM overnight_events WHERE status = 'pending' ORDER BY id LIMIT ?",
			(limit,),
		)
		for r in rows:
			path = self.app.settings.data_dir / r["path"]
			if path.is_file():
				await self.check(r["id"], path)

	async def refresh_references(self) -> None:
		"""Retake each camera's quiet frame when it's missing or stale.

		Only inside the window, only when the camera isn't firing and hasn't just
		fired (a reference with the raccoon in it would hide the raccoon). Cleared
		outside the window so every night starts fresh.
		"""
		c, h = self.cfg, self.host
		if not in_window(self.local_now(), c.window_start, c.window_end):
			self._refs.clear()
			return
		now = time.time()
		for ch in h.channels:
			ref = self._refs.get(ch)
			if ref and now - ref.ts < c.reference_minutes * 60:
				continue
			if not h.camera_online(ch) or h.motion_detected(ch):
				continue
			if now - self._last_snap.get(ch, 0) < c.cooldown_seconds:
				continue
			try:
				jpg = await h.get_snapshot(ch)
				if jpg:
					self._refs[ch] = await asyncio.to_thread(self.detector.reference, jpg, now)
			except Exception as exc:  # noqa: BLE001 - no reference just means no gate
				log.warning("reolink: reference ch%s failed: %s", ch, exc)

	# ----- checks -----

	async def scheduled_checks(self) -> None:
		"""Once a day each: recording check after the window, preflight before it."""
		now = self.local_now()
		hhmm, today = now.strftime("%H:%M"), now.date().isoformat()
		store = self.app.store
		# The night that just ended belongs to yesterday's date.
		if hhmm >= self.cfg.window_end and store.get("reolink_verified_day") != today:
			store.put("reolink_verified_day", today)
			await self.verify_recordings((now.date() - timedelta(days=1)).isoformat())
		if hhmm >= PREFLIGHT_TIME and store.get("reolink_preflight_day") != today:
			store.put("reolink_preflight_day", today)
			self.preflight()

	async def verify_recordings(self, night: str) -> dict[str, int]:
		"""Mark each kept photo of `night` recorded=1/0 from the NVR's clip list."""
		rows = self.app.store.query(
			"SELECT id, ts, channel FROM overnight_events WHERE night = ? AND status = 'kept'",
			(night,),
		)
		# Window bounds as naive local time, which is what the NVR speaks.
		base = datetime.fromisoformat(night)
		start = base + timedelta(minutes=_minutes(self.cfg.window_start))
		end = base + timedelta(days=1, minutes=_minutes(self.cfg.window_end))
		tz = spend.tz(self.app)
		clips: dict[int, list[tuple[datetime, datetime]] | None] = {}
		result = {"recorded": 0, "missing": 0}
		for r in rows:
			ch = r["channel"]
			if ch not in clips:
				try:
					# One search per camera covers the whole window.
					_, files = await self.host.request_vod_files(ch, start, end, stream="main")
				except Exception as exc:  # noqa: BLE001 - leave recorded NULL = "not checked"
					log.warning("reolink: clip search ch%s failed: %s", ch, exc)
					clips[ch] = None
					continue
				clips[ch] = [(_naive(f.start_time, tz), _naive(f.end_time, tz)) for f in files]
			if (spans := clips[ch]) is None:
				continue
			taken = datetime.fromtimestamp(r["ts"], tz).replace(tzinfo=None)
			ok = covered(taken, spans)
			result["recorded" if ok else "missing"] += 1
			self.app.store.execute(
				"UPDATE overnight_events SET recorded = ? WHERE id = ?", (int(ok), r["id"])
			)
		log.info("reolink: night %s recordings %s", night, result)
		return result

	def preflight(self) -> list[str]:
		"""Before the window opens: open a request if tonight would go unwatched."""
		problems = preflight_problems(self.host)
		if problems:
			rid = self.app.store.add_request(
				"cameras",
				"Overnight cameras not ready: " + problems[0],
				{"problems": problems},
				None,  # nothing to execute: the owner fixes it at the NVR
				dedupe="reolink:preflight",
			)
			if rid:
				self.app.bus.publish("request", id=rid)
		return problems

	# ----- housekeeping -----

	def count(self, night: str, status: str) -> int:
		r = self.app.store.one(
			"SELECT COUNT(*) AS n FROM overnight_events WHERE night = ? AND status = ?",
			(night, status),
		)
		return int(r["n"]) if r else 0

	def prune(self) -> None:
		"""Drop nights older than keep_days, and dropped photos older than dropped_keep_days."""
		today = self.local_now().date()
		short = (today - timedelta(days=self.cfg.dropped_keep_days)).isoformat()
		for r in self.app.store.query(
			"SELECT path FROM overnight_events WHERE status = 'dropped' AND night < ?", (short,)
		):
			(self.app.settings.data_dir / r["path"]).unlink(missing_ok=True)
		self.app.store.execute(
			"DELETE FROM overnight_events WHERE status = 'dropped' AND night < ?", (short,)
		)
		cutoff = (today - timedelta(days=self.cfg.keep_days)).isoformat()
		self.app.store.execute("DELETE FROM overnight_events WHERE night < ?", (cutoff,))
		if self.snap_root.is_dir():
			for d in self.snap_root.iterdir():
				if d.is_dir() and d.name < cutoff:
					shutil.rmtree(d, ignore_errors=True)
