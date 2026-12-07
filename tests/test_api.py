import re

import pytest
from fastapi.testclient import TestClient

from cybernet.api import auth
from cybernet.main import create_app
from cybernet.settings import Settings

PW = "correct-horse-battery"


@pytest.fixture
def client(tmp_path):
	settings = Settings(data_dir=tmp_path, admin_password=PW, demo=True)
	api = create_app(settings)
	with TestClient(api) as c:
		c.services = api.state.services
		yield c


def not_demo(app, monkeypatch):
	"""These tests fake the NVR; demo mode would (rightly) refuse to contact it."""
	monkeypatch.setattr(app.settings, "demo", False)
	app.configs.update_section("general", {"demo_mode": False}, actor="test")


def login(c):
	assert c.post("/api/auth/login", json={"password": PW}).status_code == 200


def hud_key(c) -> str:
	return c.services.app.vault.get("hud_key")


def open_hud(c) -> None:
	"""Switch the HUD key off, as an owner on a trusted LAN may choose to."""
	c.services.app.configs.update_section("hud", {"require_key": False}, actor="test")


def test_pages_and_snapshot(client):
	assert client.get("/").status_code == 200
	assert client.get("/config").status_code == 200
	assert client.get("/api/snapshot").status_code == 401  # HUD key required by default
	snap = client.get(f"/api/snapshot?key={hud_key(client)}").json()
	assert snap["v"] == 1 and snap["demo"] is True


def test_admin_routes_need_login(client):
	assert client.get("/api/config").status_code == 401
	assert client.post("/api/killswitch/rearm").status_code == 401
	assert client.post("/api/auth/login", json={"password": "nope"}).status_code == 401
	login(client)
	assert client.get("/api/config").status_code == 200


def test_stand_down_open_rearm_admin_only(client):
	r = client.post("/api/killswitch/stand-down", json={"source": "hud", "key": hud_key(client)})
	assert r.status_code == 200 and r.json()["tripped"] is True
	assert client.post("/api/killswitch/rearm").status_code == 401
	login(client)
	assert client.post("/api/killswitch/rearm").json()["tripped"] is False


def test_hud_key_enforced(client):
	login(client)
	client.put("/api/config/hud", json={"require_key": True})
	client.post("/api/auth/logout")
	client.cookies.clear()
	assert client.get("/api/snapshot").status_code == 401
	assert client.post("/api/killswitch/stand-down", json={"source": "hud"}).status_code == 401
	key = client.services.app.vault.get("hud_key")
	assert client.get(f"/api/snapshot?key={key}").status_code == 200
	from starlette.websockets import WebSocketDisconnect

	with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws") as ws:
		ws.receive_json()
	with client.websocket_connect(f"/ws?key={key}") as ws:
		assert ws.receive_json()["v"] == 1


def test_converse_requires_token(client):
	assert client.post("/api/chief/converse", json={"text": "hi"}).status_code == 401
	tok = client.services.app.vault.get("voice_token")
	r = client.post(
		"/api/chief/converse", json={"text": "hi"}, headers={"authorization": f"Bearer {tok}"}
	)
	assert r.status_code == 200 and '"done": true' in r.text


def test_voice_state(client):
	tok = client.services.app.vault.get("voice_token")
	assert client.post("/api/voice/state", json={"state": "speaking"}).status_code == 401
	assert (
		client.post(
			"/api/voice/state",
			json={"state": "speaking"},
			headers={"authorization": f"Bearer {tok}"},
		).status_code
		== 200
	)
	assert client.get(f"/api/snapshot?key={hud_key(client)}").json()["voice"]["state"] == "speaking"


def test_secrets_write_only(client):
	login(client)
	assert client.put("/api/secrets/gitea_read_token", json={"value": "abc"}).status_code == 200
	assert client.get("/api/secrets/gitea_read_token/reveal").status_code == 403
	cfg = client.get("/api/config").json()
	assert cfg["secrets"]["gitea_read_token"]["set"] is True
	assert "abc" not in str(cfg)
	assert client.get("/api/secrets/hive_token/reveal").json()["value"]


def test_config_validation(client):
	login(client)
	assert client.put("/api/config/gateway", json={"merge_mode": "yolo"}).status_code == 422
	assert client.put("/api/config/nope", json={}).status_code == 404
	assert (
		client.put("/api/config/gateway", json={"merge_daily_limit": 3}).json()["config"][
			"gateway"
		]["merge_daily_limit"]
		== 3
	)


def _code(c) -> str:
	return auth.ensure_setup_code(c.app.state.services.app)


def test_setup_flow(tmp_path):
	api = create_app(Settings(data_dir=tmp_path, demo=True))
	with TestClient(api) as c:
		assert c.get("/api/auth/status").json()["setup_needed"] is True
		# Without the code from the server log, nobody on the network can claim the console.
		assert c.post("/api/auth/setup", json={"password": PW}).status_code == 401
		assert c.post("/api/auth/setup", json={"password": PW, "code": "nope"}).status_code == 401
		code = _code(c)
		assert (
			c.post("/api/auth/setup", json={"password": "short", "code": code}).status_code == 400
		)
		assert c.post("/api/auth/setup", json={"password": PW, "code": code}).status_code == 200
		assert c.get("/api/config").status_code == 200
		assert c.post("/api/auth/setup", json={"password": PW, "code": code}).status_code == 409


def test_nine_character_password_allowed(tmp_path):
	api = create_app(Settings(data_dir=tmp_path, demo=True))
	with TestClient(api) as c:
		code = _code(c)
		assert (
			c.post("/api/auth/setup", json={"password": "8chars!!", "code": code}).status_code
			== 400
		)
		assert (
			c.post("/api/auth/setup", json={"password": "9chars!!!", "code": code}).status_code
			== 200
		)


def test_login_lockout(tmp_path):
	api = create_app(Settings(data_dir=tmp_path, demo=True, admin_password=PW))
	with TestClient(api) as c:
		for _ in range(auth.MAX_FAILURES):
			assert c.post("/api/auth/login", json={"password": "wrong-pass"}).status_code == 401
		# Locked out: even the right password is refused until the window passes.
		assert c.post("/api/auth/login", json={"password": PW}).status_code == 429


def test_logout_ends_the_session(tmp_path):
	api = create_app(Settings(data_dir=tmp_path, demo=True, admin_password=PW))
	with TestClient(api) as c:
		assert c.post("/api/auth/login", json={"password": PW}).status_code == 200
		cookie = c.cookies.get(auth.COOKIE)
		c.post("/api/auth/logout")
		c.cookies.set(auth.COOKIE, cookie)
		assert c.get("/api/config").status_code == 401


def test_legacy_password_hash_is_upgraded(app):
	import secrets

	salt = secrets.token_bytes(16)
	app.store.put(
		auth.PW_KEY, {"salt": salt.hex(), "hash": auth._hash(PW, salt, auth.LEGACY_SCRYPT_N)}
	)
	assert auth.check_password(app, PW)
	assert app.store.get(auth.PW_KEY)["n"] == auth.SCRYPT_N
	assert auth.check_password(app, PW) and not auth.check_password(app, "wrong")


def test_non_json_post_is_refused(client):
	# A cross-site "simple" request (text/plain, no preflight) must not reach the handlers.
	r = client.post(
		"/api/chief/converse",
		content=b'{"text":"hi","source":"hud"}',
		headers={"content-type": "text/plain"},
	)
	assert r.status_code == 415


def test_security_headers(client):
	r = client.get("/health")
	assert r.headers["x-frame-options"] == "DENY"
	assert r.headers["x-content-type-options"] == "nosniff"


def test_api_docs_off_by_default(client):
	assert client.get("/api/docs").status_code == 404
	assert client.get("/openapi.json").status_code == 404


def test_voice_settings_for_voice_service(client):
	assert client.get("/api/voice/settings").status_code == 401
	tok = client.services.app.vault.get("voice_token")
	r = client.get("/api/voice/settings", headers={"authorization": f"Bearer {tok}"})
	assert r.json() == {"tts_voice": "bm_fable:0.5,bm_george:0.5", "tts_speed": 1.0}
	login(client)
	saved = client.put("/api/config/voice", json={"tts_voice": "bf_emma", "tts_speed": 0.9}).json()
	assert saved["config"]["voice"]["tts_voice"] == "bf_emma" and "voice_push" not in saved
	assert client.put("/api/config/voice", json={"tts_speed": 5}).status_code == 422


def test_credential_marks_recorded_and_cleared(client):
	login(client)
	client.put("/api/config/kea", json={"url": "http://127.0.0.1:9", "username": "admin"})
	client.put("/api/secrets/kea_password", json={"value": "wrong"})
	r = client.post("/api/test/kea").json()
	assert r["ok"] is False
	assert r["fields"]["kea.username"]["ok"] is False and r["fields"]["kea_password"]["ok"] is False
	saved = client.get("/api/config").json()["tests"]["kea"]["fields"]
	assert set(saved) == {"kea.username", "kea_password"}
	# changing the password drops only its mark; changing the username drops the username's
	client.put("/api/secrets/kea_password", json={"value": "new"})
	assert set(client.get("/api/config").json()["tests"]["kea"]["fields"]) == {"kea.username"}
	client.put("/api/config/kea", json={"username": "admin2"})
	assert client.get("/api/config").json()["tests"]["kea"]["fields"] == {}


def test_hud_typed_chat_and_mic_mute(client):
	open_hud(client)
	r = client.post("/api/chief/converse", json={"text": "hi", "source": "hud"})
	assert (
		r.status_code == 200 and '"done": true' in r.text
	)  # HUD needs no key unless one is required
	assert (
		client.post("/api/chief/converse", json={"text": "hi", "source": "text"}).status_code == 401
	)
	assert client.get("/api/snapshot").json()["voice"]["muted"] is False
	assert (
		client.post("/api/voice/mute", json={"muted": True}).status_code == 200
	)  # HUD (no key required)
	assert client.get("/api/snapshot").json()["voice"]["muted"] is True
	login(client)
	assert client.post("/api/voice/mute", json={"muted": False}).json() == {"muted": False}
	assert client.get("/api/snapshot").json()["voice"]["muted"] is False


def test_hud_typed_chat_needs_key_when_required(client):
	login(client)
	client.put("/api/config/hud", json={"require_key": True})
	client.post("/api/auth/logout")
	client.cookies.clear()
	assert (
		client.post("/api/chief/converse", json={"text": "hi", "source": "hud"}).status_code == 401
	)
	key = client.services.app.vault.get("hud_key")
	assert (
		client.post(
			"/api/chief/converse", json={"text": "hi", "source": "hud", "key": key}
		).status_code
		== 200
	)


def test_jellyfin_image_proxy_guards(client):
	assert client.get("/api/jellyfin/image/not-an-id!").status_code == 404  # odd ids are refused
	assert client.get("/api/jellyfin/image/aa11bb22cc33").status_code == 404  # no key configured


def test_research_and_news_tests_mark_their_keys(client):
	import httpx
	import respx

	from cybernet.integrations import gnews, serper

	login(client)
	client.put("/api/secrets/serper_api_key", json={"value": "sk-serper"})
	client.put("/api/secrets/gnews_api_key", json={"value": "gn-key"})
	feed = client.get("/api/config").json()["config"]["news"]["podcast_feed"]
	pod = (
		'<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><title>Example News Hourly</title>'
		'<item><title>7PM ET</title><enclosure url="https://x/a.mp3" type="audio/mpeg"/></item></channel></rss>'
	)
	with respx.mock(assert_all_called=False) as mock:
		mock.post(f"{serper.BASE}/search").mock(
			return_value=httpx.Response(
				200, json={"organic": [{"title": "t", "link": "https://a"}]}
			)
		)
		mock.get(feed).mock(return_value=httpx.Response(200, text=pod))
		mock.get(f"{gnews.BASE}/top-headlines").mock(
			return_value=httpx.Response(200, json={"articles": [{"title": "h"}]})
		)
		r = client.post("/api/test/research").json()
		assert r["ok"] is True and r["fields"]["serper_api_key"]["ok"] is True
		n = client.post("/api/test/news").json()
		assert n["ok"] is True and n["fields"]["gnews_api_key"]["ok"] is True
		assert "Example News Hourly" in str(n)
		mock.post(f"{serper.BASE}/search").mock(return_value=httpx.Response(403))
		bad = client.post("/api/test/research").json()
		assert bad["ok"] is False and bad["fields"]["serper_api_key"]["ok"] is False


def test_favicon_served(client):
	r = client.get("/favicon.ico")
	assert r.status_code == 200 and r.content[:4] == b"\x00\x00\x01\x00"  # ICO header
	assert client.get("/static/favicon.svg").status_code == 200
	assert client.get("/static/apple-touch-icon.png").status_code == 200
	for page in ("/", "/config"):
		assert 'rel="icon"' in client.get(page).text


def test_reolink_test_button_lists_every_check(client, monkeypatch):
	from cybernet.overnight import diagnose

	async def refuse(_app):
		raise ConnectionRefusedError("10.0.0.230:443 refused")

	monkeypatch.setattr(diagnose, "_real_host", refuse)
	login(client)
	app = client.services.app
	not_demo(app, monkeypatch)
	app.vault.set("reolink_password", "nvr-test", actor="test")
	r = client.post("/api/test/reolink").json()
	assert r["ok"] is False and "Login" in r["error"]
	names = [c["name"] for c in r["checks"]]
	assert names[:2] == ["Enabled", "NVR password"] and "Login" in names
	login_check = next(c for c in r["checks"] if c["name"] == "Login")
	assert login_check["mark"] == "✗" and "refused" in login_check["detail"]


def test_reolink_marks_follow_login_not_the_poll(client, monkeypatch):
	"""A missed poll must not paint a working user and password red."""
	from cybernet.overnight import diagnose

	async def checks(_app):
		return [
			diagnose.Check("Enabled", True, "On."),
			diagnose.Check("NVR password", True, "Saved and readable."),
			diagnose.Check("Collector", False, "Has never polled the NVR."),
			diagnose.Check("Login", True, "Logged in."),
		]

	monkeypatch.setattr(diagnose, "run_checks", checks)
	login(client)
	app = client.services.app
	not_demo(app, monkeypatch)
	app.configs.update_section("reolink", {"enabled": True}, actor="test")
	app.vault.set("reolink_password", "nvr-test", actor="test")
	polls = []

	async def poll():
		polls.append(1)
		return True

	monkeypatch.setattr(client.services.collectors["reolink"], "run_once", poll)
	r = client.post("/api/test/reolink").json()
	assert polls == [1]  # the test polls first
	assert r["ok"] is False  # the collector check still fails the test...
	assert r["fields"] == {  # ...but the credentials are marked by Login alone
		"reolink.username": {"ok": True, "error": None},
		"reolink_password": {"ok": True, "error": None},
	}


def test_reolink_test_never_contacts_the_nvr_in_demo(client, monkeypatch):
	from cybernet.overnight import diagnose

	async def refuse(_app):
		raise AssertionError("demo mode contacted the NVR")

	monkeypatch.setattr(diagnose, "_real_host", refuse)
	login(client)
	app = client.services.app
	app.configs.update_section("reolink", {"enabled": True}, actor="test")
	app.vault.set("reolink_password", "nvr-test", actor="test")

	async def poll():
		raise AssertionError("demo mode polled the NVR")

	monkeypatch.setattr(client.services.collectors["reolink"], "run_once", poll)
	r = client.post("/api/test/reolink").json()
	login_check = next(c for c in r["checks"] if c["name"] == "Login")
	assert login_check["ok"] is None and "demo mode" in login_check["detail"]


def test_pages_version_their_scripts(client):
	# Every /static script and stylesheet carries the same asset hash, so a deploy busts the cache.
	for path, names in (("/", ("orb.js", "hud.js")), ("/config", ("config.js", "config.css"))):
		r = client.get(path)
		assert r.headers["cache-control"] == "no-cache"
		tags = re.findall(r'/static/([\w.-]+\.(?:js|css))\?v=([0-9a-f]{12})"', r.text)
		assert {n for n, _ in tags} >= set(names)
		assert len({v for _, v in tags}) == 1
		assert client.get(f"/static/{names[0]}?v={tags[0][1]}").status_code == 200


def test_reolink_timeout_never_marks_the_password_bad(client, monkeypatch):
	from cybernet.overnight import diagnose

	async def checks(_app):
		return [
			diagnose.Check("NVR password", True, "Saved and readable."),
			diagnose.Check("Login", False, "No answer from 10.0.0.230 within 20 s."),
		]

	monkeypatch.setattr(diagnose, "run_checks", checks)
	login(client)
	app = client.services.app
	not_demo(app, monkeypatch)
	app.configs.update_section("reolink", {"enabled": True}, actor="test")
	app.vault.set("reolink_password", "nvr-test", actor="test")

	async def poll():
		return True

	monkeypatch.setattr(client.services.collectors["reolink"], "run_once", poll)
	r = client.post("/api/test/reolink").json()
	assert r["ok"] is False and r["fields"] == {}


def test_live_nvr_login_refreshes_stale_marks(client, monkeypatch):
	"""A ✗ from an old manual Test is replaced once the collector logs in fine."""
	import time

	login(client)
	app = client.services.app
	app.configs.update_section(
		"reolink", {"enabled": True, "username": "cybercommand"}, actor="test"
	)
	app.vault.set("reolink_password", "nvr-test", actor="test")
	bad = {"ok": False, "error": "old"}
	app.store.put(
		"test_results",
		{"reolink": {"ok": False, "ts": time.time() - 86400, "fields": {"reolink_password": bad}}},
	)
	client.services.collectors["reolink"].login = {"ok": True, "ts": time.time(), "error": None}
	fields = client.get("/api/tests").json()["tests"]["reolink"]["fields"]
	assert fields == {
		"reolink.username": {"ok": True, "error": None},
		"reolink_password": {"ok": True, "error": None},
	}


def test_open_proposals_drop_off_once_executed_or_stale(client):
	"""Action Needed lists proposals still waiting; an executed one leaves and can't rerun."""
	import time

	login(client)
	store = client.services.app.store
	store.audit(actor="ops", action="run_renovate", target="", decision="proposed", trigger="t")
	fresh = store.one("SELECT MAX(id) AS id FROM audit")["id"]
	store.audit(actor="ops", action="run_renovate", target="", decision="proposed", trigger="t")
	old = store.one("SELECT MAX(id) AS id FROM audit")["id"]
	store.execute("UPDATE audit SET ts = ? WHERE id = ?", (time.time() - 8 * 86400, old))
	ids = [r["id"] for r in client.get("/api/proposals").json()["rows"]]
	assert fresh in ids and old not in ids
	# Executing logs a row with trigger proposal:<id>, whatever the gateway decides.
	store.audit(
		actor="owner",
		action="run_renovate",
		target="",
		decision="executed",
		trigger=f"proposal:{fresh}",
	)
	assert fresh not in [r["id"] for r in client.get("/api/proposals").json()["rows"]]
	assert client.post(f"/api/audit/{fresh}/execute").status_code == 409


def test_kuma_webhook_accepts_any_body_type(client):
	# Uptime Kuma can post multipart/form-data; the token alone decides (here: none, so 401
	# or 503 when Kuma is off), never a 415.
	r = client.post(
		"/api/kuma/webhook",
		content=b"--x\r\n\r\nmsg\r\n--x--",
		headers={"content-type": "multipart/form-data; boundary=x"},
	)
	assert r.status_code in (401, 503)
