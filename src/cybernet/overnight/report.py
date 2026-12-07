"""The "Overnight activity" section of Scribe's daily report.

Built by code, never by the model: Scribe writes the Markdown, then the gateway
appends this section and its inline images. So a confused or prompt-injected
report body can't change which photos are attached or where they come from.

Images go in as Graph inline attachments (`cid:`), shrunk to thumbnails because
Graph's sendMail caps the whole request at ~4 MB.
"""

import base64
import html
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image

from .. import spend
from ..core import App

log = logging.getLogger(__name__)

PER_CAMERA = 6  # thumbnails per camera, then "+N more"
THUMB_WIDTH = 480
THUMB_QUALITY = 65
# Raw image bytes allowed in one email. base64 adds a third, which keeps the
# whole sendMail request comfortably under Graph's ~4 MB limit.
BUDGET_BYTES = 2_400_000

LABELS = {"people": "person", "dog_cat": "animal"}  # NVR names -> report names
H2 = 'style="font-size:17px;margin:22px 0 6px"'
H3 = 'style="font-size:14px;margin:14px 0 4px"'
CELL = 'style="display:inline-block;margin:0 6px 8px 0;vertical-align:top;font-size:12px"'
IMG = f'style="width:{THUMB_WIDTH // 2}px;border-radius:4px;display:block"'


def thumbnail(path: Path) -> bytes:
	"""Shrink a full-size snapshot to an email thumbnail (~30-40 KB)."""
	img = Image.open(path).convert("RGB")
	img.thumbnail((THUMB_WIDTH, THUMB_WIDTH))
	buf = BytesIO()
	img.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
	return buf.getvalue()


def what(row: dict) -> str:
	"""What was seen and who says so, e.g. 'person (camera + local 0.81)'.

	camera = the NVR's own AI fired; local = our motion-gated detector, with its
	confidence. 'camera' alone means our detector couldn't check (kept anyway).
	"""
	ai = [t for t in json.loads(row["trigger"]) if t != "motion"]
	labels = json.loads(row["labels"]) if row["labels"] else {}
	if labels:
		src = "camera + local" if ai else "local"
		return ", ".join(f"{name} ({src} {score:.2f})" for name, score in labels.items())
	return ", ".join(f"{LABELS.get(t, t)} (camera)" for t in ai) or "motion"


def badge(recorded: int | None) -> str:
	if recorded == 1:
		return "✅ recorded"
	if recorded == 0:
		return '<strong style="color:#b42318">⚠️ NVR did NOT record</strong>'
	return "recording not checked"


def last_night(app: App) -> str:
	"""The report runs at 07:05, so 'last night' began on yesterday's date."""
	return (datetime.now(spend.tz(app)).date() - timedelta(days=1)).isoformat()


def off_reason(app: App) -> str | None:
	"""Why tonight's photos can't exist, or None when cameras are set up."""
	if not app.config.reolink.enabled:
		return (
			"Overnight cameras are switched off in the console (Data Sources > Overnight Cameras)."
		)
	if not app.vault.get("reolink_password"):
		return "Overnight cameras are on, but the NVR password is not set (or can no longer be decrypted), so cybercommand never logged in."
	return None


def build(app: App, night: str | None = None) -> tuple[str, list[dict]]:
	"""HTML section + Graph fileAttachment dicts.

	Always returns a section: when cameras can't run it says why, so a missing
	section can never be mistaken for a quiet night.
	"""
	cfg = app.config.reolink
	reason = off_reason(app)
	if reason:
		return f"<h2 {H2}>Overnight activity</h2><p>⚠️ {html.escape(reason)}</p>", []
	night = night or last_night(app)
	rows = app.store.query(
		"SELECT * FROM overnight_events WHERE night = ? AND status = 'kept' ORDER BY ts",
		(night,),
	)
	dropped = app.store.one(
		"SELECT COUNT(*) AS n FROM overnight_events WHERE night = ? AND status = 'dropped'",
		(night,),
	)["n"]
	pending = app.store.one(
		"SELECT COUNT(*) AS n FROM overnight_events WHERE night = ? AND status = 'pending'",
		(night,),
	)["n"]

	out = [f"<h2 {H2}>Overnight activity ({cfg.window_start}–{cfg.window_end})</h2>"]

	# Health first: an offline camera or a missing recording matters more than photos.
	src = app.store.source("reolink") or {}
	cams = (src.get("data") or {}).get("cameras") or []
	offline = [c["name"] for c in cams if not c.get("online")]
	missing = sum(1 for r in rows if r["recorded"] == 0)
	notes = []
	if not src.get("ok", True) or not cams:
		notes.append("⚠️ cybercommand could not reach the NVR, so this list may be incomplete.")
	if offline:
		notes.append("⚠️ Offline: " + html.escape(", ".join(offline)) + ".")
	if missing:
		notes.append(f"⚠️ {missing} detection(s) have no matching NVR recording.")
	if pending:
		notes.append(f"{pending} motion photo(s) could not be checked by the detector.")
	if not rows:
		notes.append("No people, vehicles or animals detected.")
	out += [f"<p>{n}</p>" for n in notes]

	by_cam: dict[str, list[dict]] = defaultdict(list)
	for r in rows:
		by_cam[r["camera"]].append(r)

	tz = spend.tz(app)
	attachments: list[dict] = []
	used = 0
	for camera, items in by_cam.items():
		out.append(f"<h3 {H3}>{html.escape(camera)} · {len(items)}</h3><div>")
		shown = 0
		for r in items:
			if shown == PER_CAMERA or used >= BUDGET_BYTES:
				break
			try:
				jpg = thumbnail(app.settings.data_dir / r["path"])
			except Exception as exc:  # noqa: BLE001 - a missing file costs one photo, not the report
				log.warning("overnight: thumbnail %s failed: %s", r["path"], exc)
				continue
			if used + len(jpg) > BUDGET_BYTES:
				break
			used += len(jpg)
			shown += 1
			cid = f"overnight-{r['id']}@cybercommand"
			attachments.append(
				{
					"@odata.type": "#microsoft.graph.fileAttachment",
					"name": Path(r["path"]).name,
					"contentType": "image/jpeg",
					"contentBytes": base64.b64encode(jpg).decode(),
					"isInline": True,
					"contentId": cid,
				}
			)
			when = datetime.fromtimestamp(r["ts"], tz).strftime("%-I:%M %p")
			out.append(
				f'<div {CELL}><img src="cid:{cid}" alt="{html.escape(camera)}" {IMG}>'
				f"{when} · {html.escape(what(r))}<br>{badge(r['recorded'])}</div>"
			)
		out.append("</div>")
		if len(items) > shown:
			out.append(
				f"<p>+{len(items) - shown} more on {html.escape(camera)} (on the server).</p>"
			)
	if dropped:
		out.append(
			f'<p style="color:#667085;font-size:12px">Filtered out as false alarms or not moving: {dropped} '
			f"(kept {cfg.dropped_keep_days} days for review).</p>"
		)
	return "".join(out), attachments
