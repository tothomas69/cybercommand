"""Process-level settings from the environment.

Only things needed before the database opens live here. Everything a person
should be able to change at runtime lives in `config.RuntimeConfig`, edited
through the configuration UI and stored in SQLite.
"""

import contextlib
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
	model_config = SettingsConfigDict(env_prefix="CYBERNET_", env_file=".env", extra="ignore")

	data_dir: Path = Path("./data")
	# 0.0.0.0 so the port can be published from a container. Run it on a trusted LAN or
	# behind a reverse proxy; don't expose it to the internet.
	host: str = "0.0.0.0"
	port: int = 8800
	# Comma-separated addresses of reverse proxies whose X-Forwarded-For/-Proto headers
	# are trusted. Set it to your proxy's address when running behind one.
	forwarded_allow_ips: str = "127.0.0.1"
	# Serve the OpenAPI docs at /api/docs.
	api_docs: bool = False
	# Fernet key for secrets at rest. Generated into data_dir on first start if unset.
	secret_key: str | None = None
	# Seeds the admin password on first start; otherwise the UI asks for one.
	admin_password: str | None = None
	# Force demo mode on (synthetic data, no outbound calls) regardless of stored config.
	demo: bool = False
	# Anthropic key; may also be stored as a secret through the UI.
	anthropic_api_key: str | None = None
	log_level: str = "info"
	# Overrides the console's voice URL. Set when the orchestrator runs in a container and
	# the voice service runs on the host (e.g. http://host.docker.internal:8810).
	voice_url: str | None = None

	@property
	def db_path(self) -> Path:
		return self.data_dir / "cybernet.db"


@lru_cache
def get_settings() -> Settings:
	s = Settings()
	s.data_dir.mkdir(parents=True, exist_ok=True)
	# The database and secrets key live here; keep them away from other local users.
	with contextlib.suppress(OSError):
		s.data_dir.chmod(0o700)
	return s
