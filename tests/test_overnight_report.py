"""The code-built 'Overnight activity' section and its inline thumbnails."""

import json
from datetime import datetime
from io import BytesIO

from PIL import Image

from cybernet import spend
from cybernet.gateway.gateway import Gateway
from cybernet.overnight import report

from .conftest import set_cfg
from .test_email_report import FakeMailer
from .test_email_report import report as daily

NIGHT = "2026-11-08"


def snap(app, name: str) -> str:
	rel = f"overnight/{NIGHT}/{name}"
	path = app.settings.data_dir / rel
	path.parent.mkdir(parents=True, exist_ok=True)
	Image.new("RGB", (2560, 1440), (40, 60, 80)).save(path, "JPEG")
	return rel


def add(app, camera, hh, status="kept", trigger=("people",), labels=None, recorded=None, n=0):
	ts = datetime(2026, 11, 9, hh, n, tzinfo=spend.tz(app)).timestamp()
	app.store.execute(
		"INSERT INTO overnight_events (ts, night, channel, camera, trigger, status, labels, recorded, path)"
		" VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?)",
		(
			ts,
			NIGHT,
			camera,
			json.dumps(list(trigger)),
			status,
			json.dumps(labels) if labels else None,
			recorded,
			snap(app, f"{camera}-{hh}{n:02d}.jpg"),
		),
	)


def enable(app):
	from cybernet.collectors.reolink import ReolinkCollector

	set_cfg(app, "reolink", enabled=True)
	app.vault.set("reolink_password", "nvr-test", actor="test")
	ReolinkCollector(app)  # creates the table
	app.store.source_ok("reolink", {"cameras": [{"name": "Deck", "online": True}]})


def test_says_so_when_cameras_disabled(app):
	html, atts = report.build(app, NIGHT)
	assert "Overnight activity" in html and "switched off" in html and atts == []


def test_says_so_when_nvr_password_missing(app):
	set_cfg(app, "reolink", enabled=True)  # on, but no password saved
	html, atts = report.build(app, NIGHT)
	assert "password is not set" in html and atts == []


async def test_daily_report_audit_says_cameras_off(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	res = await Gateway(app, mailer=m).call("scribe", "email_report", daily())
	assert res.status == "executed", res.message
	# No photos, so the checks ran and say why: switched off, no password.
	assert "camera check(s) failed" in res.message and "Enabled" in res.message
	assert "Overnight activity" in m.sent[0][1] and "Fix the first ✗" in m.sent[0][1]


def test_quiet_night(app):
	enable(app)
	html, atts = report.build(app, NIGHT)
	assert "No people, vehicles or animals detected." in html and atts == []


def test_photos_badges_and_labels(app):
	enable(app)
	add(app, "Deck", 2, recorded=1)
	add(app, "Driveway Back", 3, trigger=("motion",), labels={"vehicle": 0.7}, recorded=0)
	add(app, "Driveway Back", 4, status="dropped", trigger=("motion",))
	html, atts = report.build(app, NIGHT)
	assert len(atts) == 2 and all(a["isInline"] for a in atts)
	assert all(f"cid:{a['contentId']}" in html for a in atts)
	assert "2:00 AM · person" in html and "✅ recorded" in html
	assert "3:00 AM · vehicle (local 0.70)" in html and "2:00 AM · person (camera)" in html
	assert "3:00 AM · vehicle" in html and "NVR did NOT record" in html
	assert "1 detection(s) have no matching NVR recording" in html
	assert "Filtered out as false alarms or not moving: 1" in html
	assert len(__import__("base64").b64decode(atts[0]["contentBytes"])) < 100_000  # thumbnail


def test_six_per_camera_then_more(app):
	enable(app)
	for i in range(9):
		add(app, "Deck", 1, n=i)
	html, atts = report.build(app, NIGHT)
	assert len(atts) == 6 and "+3 more on Deck" in html


def test_offline_and_unreachable_are_flagged(app):
	enable(app)
	app.store.source_ok("reolink", {"cameras": [{"name": "Basement", "online": False}]})
	assert "Offline: Basement" in report.build(app, NIGHT)[0]
	app.store.source_error("reolink", "timeout")
	app.store.execute("UPDATE sources SET data = NULL WHERE name = 'reolink'")
	assert "could not reach the NVR" in report.build(app, NIGHT)[0]


def test_camera_names_are_escaped(app):
	enable(app)
	add(app, "<b>Deck</b>", 2)
	html, _ = report.build(app, NIGHT)
	assert "<b>Deck</b>" not in html and "&lt;b&gt;Deck&lt;/b&gt;" in html


async def test_daily_report_carries_the_photos(app, monkeypatch):
	enable(app)
	set_cfg(app, "graph", enabled=True)
	add(app, "Deck", 2, recorded=1)
	monkeypatch.setattr(report, "last_night", lambda _app: NIGHT)
	m = FakeMailer()
	res = await Gateway(app, mailer=m).call("scribe", "email_report", daily())
	assert res.status == "executed", res.message
	_, html = m.sent[0]
	assert "Overnight activity" in html and html.endswith("</div>")
	assert len(m.attachments) == 1


async def test_incident_reports_have_no_photos(app):
	enable(app)
	set_cfg(app, "graph", enabled=True)
	add(app, "Deck", 2)
	m = FakeMailer()
	await Gateway(app, mailer=m).call("scribe", "email_report", daily(kind="incident"))
	assert "Overnight activity" not in m.sent[0][1] and m.attachments is None


def test_thumbnail_is_small(tmp_path):
	big = tmp_path / "big.jpg"
	Image.new("RGB", (3840, 2160), (90, 90, 90)).save(big, "JPEG", quality=95)
	thumb = Image.open(BytesIO(report.thumbnail(big)))
	assert thumb.size == (480, 270)
