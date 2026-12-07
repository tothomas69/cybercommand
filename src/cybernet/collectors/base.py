"""Collector loop: poll a source on an interval, store a normalized result."""

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any

import httpx

from ..core import App

log = logging.getLogger(__name__)


class Collector(ABC):
	"""One data source. Subclasses implement `collect` and return JSON-able data."""

	name: str = "base"
	runs_in_demo: bool = False

	def __init__(self, app: App):
		self.app = app

	@property
	@abstractmethod
	def interval(self) -> int: ...

	@property
	def enabled(self) -> bool:
		return True

	@abstractmethod
	async def collect(self) -> Any: ...

	async def run_once(self) -> bool:
		"""Collect once and record the outcome. Returns True on success."""
		try:
			data = await self.collect()
		except Exception as exc:  # noqa: BLE001 - any failure marks the source stale, never crashes the loop
			msg = f"{type(exc).__name__}: {exc}"
			log.warning("collector %s failed: %s", self.name, msg)
			self.app.store.source_error(self.name, msg)
			self.app.bus.publish("source", name=self.name, ok=False, error=msg)
			return False
		self.app.store.source_ok(self.name, data)
		self.app.bus.publish("source", name=self.name, ok=True)
		await self.after(data)
		return True

	async def after(self, data: Any) -> None:
		"""Hook for derived events (health transitions, new PRs)."""

	async def loop(self) -> None:
		while True:
			# Demo mode replaces every real collector with the demo one, and vice versa.
			# Read-only sources with nothing to simulate (weather, devices) run in both modes.
			if self.enabled and (self.runs_in_demo or self.app.demo == (self.name == "demo")):
				await self.run_once()
			await asyncio.sleep(max(5, self.interval))


def http_client(
	base_url: str,
	*,
	headers: dict[str, str] | None = None,
	verify: bool = True,
	timeout_seconds: float = 10.0,
) -> httpx.AsyncClient:
	return httpx.AsyncClient(
		base_url=base_url.rstrip("/"), headers=headers or {}, verify=verify, timeout=timeout_seconds
	)
