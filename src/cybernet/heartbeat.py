"""Off-host heartbeat: a dead man's switch, so cybercommand going dark is noticed.

When the host running cybercommand dies, nothing in here can say so: that's the
gap this closes. Every `heartbeat_interval_seconds` it
pings a URL kept in the vault as `heartbeat_url`, on a service that lives somewhere
else and alerts the owner when the pings stop:

- healthchecks.io (or self-hosted Healthchecks): https://hc-ping.com/<uuid>
  Success is a GET of the URL, failure a POST to <url>/fail with the reason as body.
- Uptime Kuma "Push" monitor: https://kuma.example/api/push/<token>?status=up&msg=OK
  Success sends status=up, failure status=down with msg.

Pings also carry state: while any alert-level infra issue is open the ping is a
failure with the alert list, so the owner hears about it off-host even if email is broken.
The URL works like a password (anyone with it can ping), hence the vault.
"""

import asyncio
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .collectors.health import INFRA_ISSUES_KEY
from .core import App

log = logging.getLogger(__name__)
SECRET = "heartbeat_url"


def is_kuma(url: str) -> bool:
	return "/api/push/" in urlsplit(url).path


def ping_request(url: str, alerts: list[str]) -> tuple[str, str, str | None]:
	"""(method, url, body) for one ping. alerts empty = all good."""
	msg = "; ".join(alerts)[:500]
	if is_kuma(url):
		parts = urlsplit(url)
		q = {
			k: v
			for k, v in parse_qsl(parts.query, keep_blank_values=True)
			if k not in ("status", "msg")
		}
		q.update({"status": "down" if alerts else "up", "msg": msg or "OK"})
		return "GET", urlunsplit(parts._replace(query=urlencode(q))), None
	base = url.rstrip("/")
	return ("POST", f"{base}/fail", msg) if alerts else ("GET", base, None)


def open_alerts(app: App) -> list[str]:
	"""Alerts that make the ping report a failure. Acknowledged ones don't: the owner knows."""
	from .alertacks import is_acked

	return [
		i["message"][:160]
		for i in app.store.get(INFRA_ISSUES_KEY, [])
		if i.get("level") == "alert" and not is_acked(app, "infra", i["key"])
	]


class Heartbeat:
	def __init__(self, app: App, client: httpx.AsyncClient | None = None):
		self.app = app
		self.client = client
		self.last_ok: bool | None = None  # log only on changes

	async def beat(self) -> str | None:
		"""One ping. Returns 'up', 'down' or None (not configured / demo)."""
		url = self.app.secret(SECRET)
		if not url or self.app.demo:
			return None
		alerts = open_alerts(self.app)
		method, target, body = ping_request(url, alerts)
		client = self.client or httpx.AsyncClient(timeout=10)
		try:
			r = await client.request(method, target, content=body)
			ok = r.status_code < 300
		except httpx.HTTPError as exc:
			ok = False
			log.warning("heartbeat ping failed: %s", exc)
		finally:
			if self.client is None:
				await client.aclose()
		if ok != self.last_ok:
			log.info("heartbeat ping %s", "delivered" if ok else "NOT delivered")
			self.last_ok = ok
		return "down" if alerts else "up"

	async def loop(self) -> None:
		await asyncio.sleep(30)  # give the collectors a first pass before saying "up"
		while True:
			try:
				await self.beat()
			except Exception:  # noqa: BLE001 - the heartbeat must never stop
				log.exception("heartbeat failed")
			await asyncio.sleep(max(30, self.app.config.general.heartbeat_interval_seconds))
