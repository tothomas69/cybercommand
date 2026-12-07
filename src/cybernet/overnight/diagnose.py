"""Overnight camera self-checks: run on demand from the console, and automatically
when a daily report has no photos, so "no photos" never means "go guess".

Each check is independent where it can be: a missing password still lets us
report on the detector and disk, and a failed login still shows whether the
running collector was healthy. Checks that depend on a failed one are marked
skipped rather than failed, so the first ✗ is the one to fix.

Read-only, like the collector: a fresh login, one snapshot, a logout. It never
changes an NVR setting.
"""

import asyncio
import contextlib
import html
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..collectors.reolink import is_auth_failure
from ..core import App
from . import report

LOGIN_TIMEOUT = 20  # seconds: a wedged NVR must not hang the daily report
SNAPSHOT_TIMEOUT = 15
# The collector polls every interval; older than this many polls counts as stalled.
STALE_POLLS = 4


@dataclass
class Check:
	name: str
	ok: bool | None  # True pass, False fail, None skipped
	detail: str
	# For Login only: what this says about the user/password. True accepted, False
	# rejected, None unknown (timeout, no route...), so the console's ✓/✗ stay honest.
	cred: bool | None = None

	@property
	def mark(self) -> str:
		return {True: "✓", False: "✗", None: "–"}[self.ok]


HostFactory = Callable[[App], Awaitable[Any]]


async def _real_host(app: App) -> Any:
	"""A separate login from the collector's, so the test proves the credentials themselves."""
	from reolink_aio.api import Host

	cfg = app.config.reolink
	host = Host(cfg.host, cfg.username, app.vault.get("reolink_password") or "", use_https=True)
	try:
		await host.get_host_data()
	except BaseException:  # incl. the caller's timeout: don't leave a session on the NVR
		with contextlib.suppress(Exception):
			await host.logout()
		raise
	return host


def _password_state(app: App) -> tuple[bool, str]:
	"""Distinguish 'never saved' from 'saved but unreadable' (secrets key changed)."""
	saved = app.store.one("SELECT 1 AS x FROM secrets WHERE name = 'reolink_password'")
	if not saved:
		return False, "No NVR password saved."
	if not app.vault.get("reolink_password"):
		return (
			False,
			"A password is saved but can't be decrypted: the secrets key changed. Re-enter it.",
		)
	return True, "Saved and readable."


async def run_checks(app: App, connect: HostFactory | None = None) -> list[Check]:
	cfg = app.config.reolink
	checks: list[Check] = []
	add = lambda name, ok, detail: checks.append(Check(name, ok, detail))  # noqa: E731

	add("Enabled", cfg.enabled, "On." if cfg.enabled else "Switched off in the console.")
	pw_ok, pw_detail = _password_state(app)
	add("NVR password", pw_ok, pw_detail)

	# --- what the running collector last saw (no network) ---
	src = app.store.source("reolink")
	if not src:
		if cfg.enabled and pw_ok:
			add("Collector", False, "Has never polled the NVR.")
		else:
			add(
				"Collector",
				None,
				"Not running: " + ("no usable password." if cfg.enabled else "switched off."),
			)
	else:
		age = time.time() - (src.get("ts") or 0)
		stale = age > STALE_POLLS * cfg.interval_seconds
		if not src.get("ok"):
			add(
				"Collector", False, f"Last poll failed {int(age // 60)} min ago: {src.get('error')}"
			)
		elif stale:
			add(
				"Collector",
				False,
				f"No poll for {int(age // 60)} min; the collector looks stalled.",
			)
		else:
			add("Collector", True, f"Polled {int(age)} s ago.")
		events = (src.get("data") or {}).get("events_active") if src.get("ok") else None
		if events is None:
			add("Push events", None, "Unknown: the collector isn't healthy.")
		elif events:
			add("Push events", True, "Subscribed: motion and AI alerts will arrive.")
		else:
			add("Push events", False, "Not subscribed: no photos will be taken.")

	# --- a fresh login and a look around ---
	host = None
	if app.demo and connect is None:
		add("Login", None, "Skipped: demo mode never contacts the NVR.")
	elif not pw_ok:
		add("Login", None, "Skipped: no usable password.")
	else:
		try:
			host = await asyncio.wait_for((connect or _real_host)(app), LOGIN_TIMEOUT)
			add("Login", True, f"Logged in to {host.nvr_name} at {cfg.host} as {cfg.username}.")
			checks[-1].cred = True
		except TimeoutError:
			add("Login", False, f"No answer from {cfg.host} within {LOGIN_TIMEOUT} s.")
		except Exception as exc:  # noqa: BLE001 - the message is the diagnosis
			add("Login", False, f"{type(exc).__name__}: {exc}"[:300])
			checks[-1].cred = False if is_auth_failure(exc) else None

	online: list[int] = []
	if host is None:
		for name in ("Cameras", "Hard drive", "Snapshot"):
			add(name, None, "Skipped: not logged in.")
	else:
		try:
			chans = list(host.channels)
			online = [ch for ch in chans if host.camera_online(ch)]
			off = [host.camera_name(ch) for ch in chans if ch not in online]
			ai = sum(1 for ch in online if host.ai_supported(ch))
			add(
				"Cameras",
				bool(chans) and not off,
				f"{len(online)}/{len(chans)} online, {ai} with NVR AI"
				+ (f"; offline: {', '.join(off)}" if off else "")
				+ ("" if chans else "; the NVR lists no cameras for this user"),
			)
			disks = range(len(host.hdd_list))
			bad = [i for i in disks if not host.hdd_available(i)]
			add(
				"Hard drive",
				bool(disks) and not bad,
				"No drive reported."
				if not disks
				else ", ".join(
					f"disk {i}: {'OK' if i not in bad else 'NOT mounted'} ({host.hdd_storage(i)}% used)"
					for i in disks
				),
			)
			if online:
				ch = online[0]
				jpg = await asyncio.wait_for(host.get_snapshot(ch), SNAPSHOT_TIMEOUT)
				add(
					"Snapshot",
					bool(jpg),
					f"{host.camera_name(ch)}: {len(jpg or b'') // 1024} KB"
					if jpg
					else f"{host.camera_name(ch)} returned no image.",
				)
			else:
				add("Snapshot", None, "Skipped: no camera online.")
		except Exception as exc:  # noqa: BLE001
			add("NVR query", False, f"{type(exc).__name__}: {exc}"[:300])
		finally:
			with contextlib.suppress(Exception):  # best effort
				await host.logout()

	# --- local pieces ---
	model = Path(cfg.detector_model)
	if not model.is_file():
		add(
			"Detector", False, f"Model file missing: {model}. Cameras without AI can't be filtered."
		)
	else:
		try:
			from .detect import Detector

			await asyncio.to_thread(lambda: Detector(model, cfg.detect_threshold).session)
			add("Detector", True, f"{model.name} loads.")
		except Exception as exc:  # noqa: BLE001
			add("Detector", False, f"{type(exc).__name__}: {exc}"[:300])

	root = app.settings.data_dir / "overnight"
	try:
		root.mkdir(parents=True, exist_ok=True)
		probe = root / ".write-test"
		probe.write_bytes(b"ok")
		probe.unlink()
		add("Photo storage", True, f"{root} is writable.")
	except Exception as exc:  # noqa: BLE001
		add("Photo storage", False, f"{root}: {exc}"[:300])

	night = report.last_night(app)
	try:
		rows = app.store.query(
			"SELECT status, COUNT(*) AS n FROM overnight_events WHERE night = ? GROUP BY status",
			(night,),
		)
		counts = {r["status"]: r["n"] for r in rows}
	except Exception:  # noqa: BLE001 - table not created yet: the collector never started
		counts = None
	if counts is None:
		add("Last night", None, "No camera table yet: the collector has never started.")
	else:
		add(
			"Last night",
			None,
			f"Night of {night}: {counts.get('kept', 0)} kept, {counts.get('pending', 0)} pending, "
			f"{counts.get('dropped', 0)} filtered out.",
		)
	return checks


def failed(checks: list[Check]) -> list[Check]:
	return [c for c in checks if c.ok is False]


def summary(checks: list[Check]) -> str:
	bad = failed(checks)
	if not bad:
		return f"all {sum(1 for c in checks if c.ok)} camera checks passed"
	return f"{len(bad)} camera check(s) failed: " + "; ".join(f"{c.name}: {c.detail}" for c in bad)


def as_dicts(checks: list[Check]) -> list[dict]:
	return [asdict(c) | {"mark": c.mark} for c in checks]


def render(checks: list[Check]) -> str:
	"""HTML table for the report (email clients ignore CSS classes, so inline styles)."""
	color = {True: "#067647", False: "#b42318", None: "#667085"}
	rows = "".join(
		f'<tr><td style="padding:2px 8px 2px 0;color:{color[c.ok]}">{c.mark}</td>'
		f'<td style="padding:2px 12px 2px 0;white-space:nowrap"><b>{html.escape(c.name)}</b></td>'
		f"<td>{html.escape(c.detail)}</td></tr>"
		for c in checks
	)
	# A bold heading that says what this is and why it's here: it only shows on a night
	# with no photos, to prove the cameras and NVR were working (not broken).
	title = "Camera &amp; NVR health check (runs when there are no overnight photos)"
	verdict = (
		"✓ Everything is working, so no photos means a quiet night."
		if not failed(checks)
		else "✗ Something is broken, so photos may have been missed. Fix the first ✗."
	)
	return (
		f'<h3 style="font-size:14px;margin:14px 0 4px">{title}</h3>'
		f'<p style="margin:0 0 4px">{verdict}</p><table style="font-size:12px;border-collapse:collapse">{rows}</table>'
	)
