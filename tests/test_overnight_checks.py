"""Overnight camera self-checks: each failure names itself, dependents are skipped."""

import asyncio
import time

import pytest

from cybernet.collectors.reolink import ReolinkCollector
from cybernet.gateway.gateway import Gateway
from cybernet.overnight import diagnose

from .conftest import set_cfg
from .test_email_report import FakeMailer
from .test_email_report import report as daily


class NVR:
	"""Just enough of reolink_aio.Host for the checks."""

	def __init__(self, offline=(), disks=(True,), snap=b"\xff\xd8" + b"x" * 4096, channels=(0, 1)):
		self.nvr_name, self.channels = "RLN16-410", list(channels)
		self.offline, self.hdd_list, self.snap = set(offline), list(disks), snap
		self.logged_out = False

	def camera_online(self, ch):
		return ch not in self.offline

	def camera_name(self, ch):
		return f"cam{ch}"

	def ai_supported(self, ch):
		return ch == 0

	def hdd_available(self, i):
		return self.hdd_list[i]

	def hdd_storage(self, i):
		return 41

	async def get_snapshot(self, ch):
		return self.snap

	async def logout(self):
		self.logged_out = True


REAL_HOST = diagnose._real_host  # kept before no_network swaps it out


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
	async def refuse(_app):
		raise AssertionError("a test tried to log in to the real NVR")

	monkeypatch.setattr(diagnose, "_real_host", refuse)


def ready(app, tmp_path, events=True):
	set_cfg(app, "reolink", enabled=True, detector_model=str(tmp_path / "none.onnx"))
	app.vault.set("reolink_password", "nvr-test", actor="test")
	ReolinkCollector(app)  # creates the table
	app.store.source_ok("reolink", {"events_active": events, "cameras": []})


def by_name(checks):
	return {c.name: c for c in checks}


async def test_healthy_nvr(app, tmp_path):
	ready(app, tmp_path)
	nvr = NVR()

	async def connect(_app):
		return nvr

	c = by_name(await diagnose.run_checks(app, connect))
	for name in (
		"Enabled",
		"NVR password",
		"Collector",
		"Push events",
		"Login",
		"Cameras",
		"Hard drive",
		"Snapshot",
		"Photo storage",
	):
		assert c[name].ok is True, (name, c[name].detail)
	assert "2/2 online, 1 with NVR AI" in c["Cameras"].detail
	assert nvr.logged_out  # the test login never lingers on the NVR
	# Only the missing model fails here.
	assert [x.name for x in diagnose.failed(list(c.values()))] == ["Detector"]


async def test_bad_login_skips_what_depends_on_it(app, tmp_path):
	ready(app, tmp_path)

	async def connect(_app):
		raise PermissionError("login failed: wrong password")

	c = by_name(await diagnose.run_checks(app, connect))
	assert c["Login"].ok is False and "wrong password" in c["Login"].detail
	assert all(c[n].ok is None for n in ("Cameras", "Hard drive", "Snapshot"))


async def test_unreachable_nvr_times_out(app, tmp_path, monkeypatch):
	ready(app, tmp_path)
	monkeypatch.setattr(diagnose, "LOGIN_TIMEOUT", 0.05)

	async def connect(_app):
		await asyncio.sleep(5)

	c = by_name(await diagnose.run_checks(app, connect))
	assert c["Login"].ok is False and "No answer" in c["Login"].detail


async def test_offline_camera_bad_disk_and_no_push(app, tmp_path):
	ready(app, tmp_path, events=False)

	async def connect(_app):
		return NVR(offline={1}, disks=(False,))

	c = by_name(await diagnose.run_checks(app, connect))
	assert c["Cameras"].ok is False and "offline: cam1" in c["Cameras"].detail
	assert c["Hard drive"].ok is False and "NOT mounted" in c["Hard drive"].detail
	assert c["Push events"].ok is False


async def test_stalled_collector(app, tmp_path):
	ready(app, tmp_path)
	app.store.execute("UPDATE sources SET ts = ? WHERE name = 'reolink'", (time.time() - 3600,))

	async def connect(_app):
		return NVR()

	c = by_name(await diagnose.run_checks(app, connect))
	assert c["Collector"].ok is False and "stalled" in c["Collector"].detail


async def test_password_saved_but_unreadable(app, tmp_path, monkeypatch):
	ready(app, tmp_path)
	monkeypatch.setattr(
		app.vault, "get", lambda name: None
	)  # what a changed secrets key looks like
	c = by_name(await diagnose.run_checks(app, None))
	assert c["NVR password"].ok is False and "can't be decrypted" in c["NVR password"].detail
	assert c["Login"].ok is None


async def test_report_with_no_photos_carries_the_checks(app, tmp_path, monkeypatch):
	ready(app, tmp_path)
	set_cfg(app, "general", demo_mode=False)
	set_cfg(app, "graph", enabled=True)

	async def connect(_app):
		return NVR()

	monkeypatch.setattr(diagnose, "_real_host", connect)
	m = FakeMailer()
	res = await Gateway(app, mailer=m).call("scribe", "email_report", daily())
	assert res.status == "executed", res.message
	html = m.sent[0][1]
	assert "Overnight activity" in html and "Login" in html and "RLN16-410" in html
	assert "with no camera photos" in res.message and "Detector" in res.message


async def test_failed_login_logs_out(app, monkeypatch):
	"""A login that dies half-way must not leave a session open on the NVR."""
	import reolink_aio.api

	hosts = []

	class Host:
		def __init__(self, *args, **kwargs):
			self.logged_out = False
			hosts.append(self)

		async def get_host_data(self):
			raise RuntimeError("capabilities query failed")

		async def logout(self):
			self.logged_out = True

	monkeypatch.setattr(reolink_aio.api, "Host", Host)
	app.vault.set("reolink_password", "nvr-test", actor="test")
	with pytest.raises(RuntimeError):
		await REAL_HOST(app)
	assert hosts and hosts[0].logged_out


def test_render_escapes_details():
	out = diagnose.render([diagnose.Check("Login", False, "<script>")])
	assert "<script>" not in out and "&lt;script&gt;" in out


@pytest.mark.parametrize(
	"ok,expect", [(True, "all 1 camera checks passed"), (False, "1 camera check(s) failed")]
)
def test_summary(ok, expect):
	assert diagnose.summary([diagnose.Check("Login", ok, "x")]).startswith(expect)


class CredentialsInvalidError(Exception):
	"""Stands in for reolink_aio's: matched by name, so no import is needed."""


async def test_login_verdict_on_credentials(app, tmp_path, monkeypatch):
	ready(app, tmp_path)

	async def rejected(_app):
		try:
			raise CredentialsInvalidError("Invalid credentials during login")
		except CredentialsInvalidError as exc:
			raise RuntimeError("login failed") from exc  # wrapped, as reolink_aio does

	c = by_name(await diagnose.run_checks(app, rejected))
	assert c["Login"].ok is False and c["Login"].cred is False

	monkeypatch.setattr(diagnose, "LOGIN_TIMEOUT", 0.05)

	async def slow(_app):
		await asyncio.sleep(5)

	c = by_name(await diagnose.run_checks(app, slow))
	assert c["Login"].ok is False and c["Login"].cred is None  # a timeout isn't a bad password
