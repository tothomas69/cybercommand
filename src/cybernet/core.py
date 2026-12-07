"""Shared application context and an in-process event bus."""

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from .config import ConfigManager, RuntimeConfig, Vault
from .settings import Settings
from .store import Store

log = logging.getLogger(__name__)

# Actor id for anything the signed-in owner does from the console. HUMAN_ACTORS also
# accepts ids written by earlier versions, so old audit rows still read as human.
OWNER = "owner"
HUMAN_ACTORS = frozenset({OWNER, "admin", "tom"})


@dataclass
class Event:
	kind: str
	data: dict[str, Any] = field(default_factory=dict)


class Bus:
	"""Fan-out pub/sub. Each subscriber gets its own bounded queue; a slow
	subscriber drops its oldest events rather than blocking publishers."""

	def __init__(self) -> None:
		self._subs: list[asyncio.Queue[Event]] = []

	def subscribe(self, maxsize: int = 500) -> asyncio.Queue[Event]:
		q: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
		self._subs.append(q)
		return q

	def unsubscribe(self, q: asyncio.Queue[Event]) -> None:
		if q in self._subs:
			self._subs.remove(q)

	def publish(self, kind: str, **data: Any) -> None:
		ev = Event(kind, data)
		for q in list(self._subs):
			if q.full():
				with contextlib.suppress(asyncio.QueueEmpty):
					q.get_nowait()
			q.put_nowait(ev)


@dataclass
class App:
	"""Everything a component needs, passed explicitly instead of via globals."""

	settings: Settings
	store: Store
	vault: Vault
	configs: ConfigManager
	bus: Bus

	@property
	def config(self) -> RuntimeConfig:
		return self.configs.config

	@property
	def demo(self) -> bool:
		return self.settings.demo or self.config.general.demo_mode

	@property
	def voice_url(self) -> str:
		return (self.settings.voice_url or self.config.voice.url).rstrip("/")

	def secret(self, name: str) -> str | None:
		if name == "anthropic_api_key" and self.settings.anthropic_api_key:
			return self.settings.anthropic_api_key
		return self.vault.get(name)
