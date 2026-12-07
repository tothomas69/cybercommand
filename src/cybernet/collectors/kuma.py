"""Uptime Kuma (2.x): read its monitors from /metrics, and let its webhook poke us.

Read: GET {url}/metrics with HTTP Basic auth, empty username, the Kuma API key as
the password (Settings -> API Keys). Kuma reports every monitor as Prometheus
gauges; we keep status (1 up, 0 down, 2 pending, 3 maintenance), response time,
certificate days left/validity and 1-day uptime when Kuma exposes it.

Push: Kuma's Webhook notification POSTs to /api/kuma/webhook with our token in an
Authorization header. The body is never trusted: it only makes us re-read /metrics
right away, so a forged call can at worst cause one extra poll.
"""

import re
from typing import Any

import httpx

from .base import Collector

STATUS = {0: "down", 1: "up", 2: "pending", 3: "maintenance"}
_LINE_RE = re.compile(r"^([a-zA-Z_:][\w:]*)(?:\{(.*)\})?\s+(\S+)")
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
WANTED = {
	"monitor_status",
	"monitor_response_time",
	"monitor_cert_days_remaining",
	"monitor_cert_is_valid",
	"monitor_uptime_ratio",
}


def parse_metrics(text: str) -> list[dict[str, Any]]:
	"""Prometheus text -> one dict per Kuma monitor, sorted down-first then by name."""
	mons: dict[str, dict[str, Any]] = {}
	for raw in text.splitlines():
		if not raw or raw.startswith("#"):
			continue
		m = _LINE_RE.match(raw)
		if not m or m[1] not in WANTED:
			continue
		labels = {
			k: v.replace('\\"', '"').replace("\\\\", "\\") for k, v in _LABEL_RE.findall(m[2] or "")
		}
		try:
			value = float(m[3])
		except ValueError:
			continue
		name = labels.get("monitor_name") or ""
		key = labels.get("monitor_id") or name
		if not key:
			continue
		mon = mons.setdefault(
			key,
			{
				"id": labels.get("monitor_id") or "",
				"name": name,
				"type": labels.get("monitor_type") or "",
				"target": labels.get("monitor_url") or labels.get("monitor_hostname") or "",
				"status": None,
				"response_ms": None,
				"cert_days": None,
				"cert_valid": None,
				"uptime_1d": None,
			},
		)
		if value != value:  # NaN: Kuma has no value yet
			continue
		if m[1] == "monitor_status":
			mon["status"] = STATUS.get(int(value), "unknown")
		elif m[1] == "monitor_response_time":
			mon["response_ms"] = round(value) if value >= 0 else None
		elif m[1] == "monitor_cert_days_remaining":
			mon["cert_days"] = int(value)
		elif m[1] == "monitor_cert_is_valid":
			mon["cert_valid"] = bool(value)
		elif m[1] == "monitor_uptime_ratio" and labels.get("window") == "1d":
			mon["uptime_1d"] = round(value * 100, 2)
	order = {"down": 0, "pending": 1, "unknown": 2, "maintenance": 3, "up": 4, None: 5}
	return sorted(
		(m for m in mons.values() if m["status"] is not None),
		key=lambda m: (order.get(m["status"], 5), m["name"].lower()),
	)


async def fetch(url: str, api_key: str, verify_tls: bool = True) -> list[dict[str, Any]]:
	async with httpx.AsyncClient(timeout=15, verify=verify_tls, follow_redirects=True) as http:
		r = await http.get(url.rstrip("/") + "/metrics", auth=("", api_key))
		if r.status_code in (401, 403):
			raise PermissionError(f"Kuma refused the API key (HTTP {r.status_code})")
		r.raise_for_status()
		return parse_metrics(r.text)


class KumaCollector(Collector):
	name = "kuma"

	@property
	def interval(self) -> int:
		return self.app.config.kuma.interval_seconds

	@property
	def enabled(self) -> bool:
		c = self.app.config.kuma
		return c.enabled and bool(c.url)

	async def collect(self) -> dict:
		cfg = self.app.config.kuma
		key = self.app.secret("kuma_api_key")
		if not key:
			raise RuntimeError("Kuma API key not set (Data sources > Uptime Kuma)")
		ignored = {n.strip().lower() for n in cfg.ignore_monitors if n.strip()}
		mons = [
			m for m in await fetch(cfg.url, key, cfg.verify_tls) if m["name"].lower() not in ignored
		]
		counts = {
			s: sum(1 for m in mons if m["status"] == s)
			for s in ("up", "down", "pending", "maintenance")
		}
		return {"monitors": mons, "counts": counts, "total": len(mons)}
