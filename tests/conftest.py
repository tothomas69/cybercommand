import pytest

from cybernet.api import auth
from cybernet.config import ConfigManager, Vault
from cybernet.core import App, Bus
from cybernet.gateway import Gateway
from cybernet.settings import Settings
from cybernet.store import Store


@pytest.fixture(autouse=True)
def _fast_auth(monkeypatch):
	"""Cheap scrypt and a clean lockout table for each test."""
	monkeypatch.setattr(auth, "SCRYPT_N", 2**12)
	monkeypatch.setattr(auth, "LEGACY_SCRYPT_N", 2**10)
	auth._failures.clear()
	auth.clear_setup_code()


@pytest.fixture
def app(tmp_path) -> App:
	settings = Settings(data_dir=tmp_path, secret_key=None, demo=False)
	store = Store(settings.db_path)
	vault = Vault(store, None, tmp_path)
	vault.ensure_generated()
	a = App(
		settings=settings,
		store=store,
		vault=vault,
		configs=ConfigManager(store, vault.ledger),
		bus=Bus(),
	)
	yield a
	store.close()


@pytest.fixture
def demo_app(app) -> App:
	cfg = app.config.model_copy(deep=True)
	cfg.general.demo_mode = True
	app.configs.save(cfg, actor="test")
	return app


@pytest.fixture
def gateway(app) -> Gateway:
	return Gateway(app)


def set_cfg(app: App, section: str, **values) -> None:
	app.configs.update_section(section, values, actor="test")


def stack(name="arrstack", state="DEGRADED", streak=3, health="unhealthy", age=3600, updated=None):
	return {
		"name": name,
		"stack": name,
		"environment": "arrstack",
		"endpoint_id": 3,
		"stack_id": 7,
		"state": state,
		"unhealthy_streak": streak,
		"git_path": "arrstack/docker-compose.yml",
		"git_ref": "refs/heads/main",
		"updated": updated,
		"containers": [
			{
				"id": "c1",
				"name": "sonarr",
				"image": "sonarr:4",
				"health": health,
				"status": "x",
				"age_seconds": age,
			},
			{
				"id": "c2",
				"name": "radarr",
				"image": "radarr:5",
				"health": "up",
				"status": "Up",
				"age_seconds": age,
			},
		],
	}


def put_stacks(app: App, *stacks) -> None:
	app.store.source_ok(
		"portainer", {"stacks": list(stacks), "services": {"up": 1, "total": 2}, "environments": []}
	)


def pr(
	number=41,
	bump="minor",
	ci="success",
	author="renovate-bot",
	paths=("arrstack/docker-compose.yml",),
):
	return {
		"repo": "homelab/stacks",
		"number": number,
		"title": f"Update thing #{number}",
		"author": author,
		"renovate": author == "renovate-bot",
		"head_sha": f"sha{number}",
		"head_ref": "renovate/x",
		"url": None,
		"mergeable": True,
		"bump": bump,
		"ci": ci,
		"paths": list(paths),
		"changes": [],
	}


def put_prs(app: App, *prs) -> None:
	app.store.source_ok(
		"gitea", {"prs": list(prs), "renovate": {"pending": len(prs), "ready": 0, "majors": 0}}
	)


def unfence(text: str):
	"""The JSON inside one <untrusted_data> block."""
	import json

	body = text.split("\n", 1)[1].rsplit("\n</untrusted_data>", 1)[0]
	return json.loads(body)
