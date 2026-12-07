"""A saved secret, the console password or the settings can't change without a record of who did it.

Every change through cybercommand is audited (who, from where) and appended to the
secrets ledger outside the database. Anything that changes the database another
way (a rollback, a restored copy, a direct write) is put back and reported.
"""

import shutil

from fastapi.testclient import TestClient

from cybernet.api import auth
from cybernet.config import CONFIG_KEY, ConfigManager, Vault
from cybernet.main import build_services, create_app
from cybernet.settings import Settings
from cybernet.store import Store

PW = "correct-horse-battery"
SAFARI = (
	"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
	"(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)


def audit(app, action=None):
	return app.store.audit_rows(limit=1000, action=action)


def test_every_change_names_who(app):
	app.vault.set("reolink_password", "nvr-1", actor="owner", via="10.0.1.9, Safari on macOS")
	app.vault.set("reolink_password", None, actor="owner", via="10.0.1.9, Safari on macOS")
	rows = [r for r in audit(app) if r["target"] == "reolink_password"]
	assert [(r["action"], r["actor"], r["detail"]) for r in rows] == [
		("secret_clear", "owner", {"via": "10.0.1.9, Safari on macOS"}),
		("secret_change", "owner", {"via": "10.0.1.9, Safari on macOS"}),
	]
	ops = [
		(e["op"], e["actor"]) for e in app.vault.ledger.entries if e["name"] == "reolink_password"
	]
	assert ops == [("set", "owner"), ("clear", "owner")]
	assert "nvr-1" not in app.vault.ledger.path.read_text()  # encrypted, like the database


def test_console_shows_who_and_where_and_save_never_clears(tmp_path):
	api = create_app(Settings(data_dir=tmp_path, admin_password=PW, demo=True))
	with TestClient(api) as c:
		assert c.post("/api/auth/login", json={"password": PW}).status_code == 200
		# A client-supplied X-Forwarded-For is ignored: only uvicorn, for a trusted proxy,
		# may turn it into the client address.
		h = {"x-forwarded-for": "192.0.2.9", "user-agent": SAFARI}
		r = c.put("/api/secrets/reolink_password", json={"value": "nvr-1"}, headers=h)
		st = r.json()["secrets"]["reolink_password"]
		assert st["set"] and st["by"] == "owner" and st["via"] == "testclient, Safari on macOS"
		# An empty save used to clear the secret silently; now it's refused.
		assert c.put("/api/secrets/reolink_password", json={"value": "  "}).status_code == 400
		assert api.state.services.app.vault.get("reolink_password") == "nvr-1"
		# Settings saves name who too.
		c.put("/api/config/reolink", json={"enabled": True}, headers=h)
		e = api.state.services.app.vault.ledger.state("settings")
		assert e["actor"] == "owner" and e["via"] == "testclient, Safari on macOS"


def test_vanished_secret_is_put_back_and_reported_once(app):
	app.vault.reconcile()  # baseline
	app.vault.set("reolink_password", "nvr-1", actor="owner", via="10.0.1.9, Safari on macOS")
	app.store.execute("DELETE FROM secrets WHERE name = 'reolink_password'")  # not through the app

	alerts = app.vault.reconcile()
	assert len(alerts) == 1 and "vanished" in alerts[0] and "no record of who did it" in alerts[0]
	assert "owner from 10.0.1.9, Safari on macOS" in alerts[0]
	assert app.vault.get("reolink_password") == "nvr-1"
	assert audit(app, "secret_vanished")[0]["decision"] == "alert"
	assert audit(app, "secret_restore")[0]["actor"] == "vault-watch"
	assert [r["title"] for r in app.store.requests()] == [
		"Reolink NVR password (cybercommand account) vanished with no record of who did it"
	]
	assert app.vault.reconcile() == []  # back in step: nothing more to say


def test_changed_secret_is_put_back(app):
	app.vault.reconcile()
	app.vault.set("kea_password", "right", actor="owner")
	app.store.execute(
		"UPDATE secrets SET ciphertext = ? WHERE name = 'kea_password'",
		(app.vault.fernet.encrypt(b"wrong"),),
	)
	assert "changed" in app.vault.reconcile()[0]
	assert app.vault.get("kea_password") == "right"


def test_secret_from_nowhere_is_kept_but_reported(app):
	app.vault.reconcile()
	app.store.execute(
		"INSERT INTO secrets(name, ciphertext, updated) VALUES('gnews_api_key', ?, 0)",
		(app.vault.fernet.encrypt(b"planted"),),
	)
	assert "appeared" in app.vault.reconcile()[0]
	assert app.vault.get("gnews_api_key") == "planted"
	assert app.vault.reconcile() == []


def test_first_run_records_a_baseline_without_alerts(tmp_path):
	store = Store(tmp_path / "cybernet.db")
	old = Vault(store, None, tmp_path)
	old.set("kea_password", "k", actor="owner")
	old.ledger.path.unlink()  # a database from before the ledger existed
	vault = Vault(store, None, tmp_path)
	assert vault.reconcile("startup") == []
	assert {e["name"] for e in vault.ledger.entries if e["op"] == "baseline"} >= {"kea_password"}
	assert store.audit_rows(action="secret_ledger_start")


def test_database_rollback_is_undone_at_startup(tmp_path):
	"""The case that kept happening: saved, then gone after a restart, with no trace."""
	settings = Settings(data_dir=tmp_path, admin_password=PW, demo=True)
	s = build_services(settings)
	s.app.store.close()
	shutil.copy(settings.db_path, tmp_path / "before.db")  # the copy we 'roll back' to

	s = build_services(settings)
	s.app.vault.set("reolink_password", "nvr-1", actor="owner", via="10.0.1.9, Safari on macOS")
	s.app.configs.update_section("reolink", {"enabled": True}, actor="owner", via="10.0.1.9")
	auth.set_password(s.app, "a-newer-password", actor="owner", via="10.0.1.9")
	s.app.store.close()
	shutil.copy(tmp_path / "before.db", settings.db_path)  # rollback: all three are gone

	s = build_services(settings)
	assert s.app.vault.get("reolink_password") == "nvr-1"
	assert s.app.config.reolink.enabled is True  # settings came back before they were loaded
	assert auth.check_password(s.app, "a-newer-password")  # not reset to the env password
	kinds = {
		r["target"]: r["action"]
		for r in s.app.store.audit_rows(limit=1000)
		if r["decision"] == "alert"
	}
	assert kinds == {
		"reolink_password": "secret_vanished",
		"settings": "secret_changed",
		"console_password": "secret_changed",
	}
	s.app.store.close()


def test_console_password_changes_are_audited(app):
	auth.set_password(app, "first-password", actor="owner", via="10.0.1.9")
	row = audit(app, "console_password_change")[0]
	assert row["actor"] == "owner" and row["detail"] == {"via": "10.0.1.9"}
	assert app.vault.ledger.state("console_password")["actor"] == "owner"


def test_settings_defaults_on_an_empty_database_are_attributed(tmp_path):
	store = Store(tmp_path / "cybernet.db")
	vault = Vault(store, None, tmp_path)
	ConfigManager(store, vault.ledger)
	assert store.get(CONFIG_KEY)
	e = vault.ledger.state("settings")
	assert e["actor"] == "startup" and "defaults" in e["via"]
