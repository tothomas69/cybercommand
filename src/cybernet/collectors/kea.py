"""Kea dhcp4 lease counts and phone presence, from the dhcp4 HTTP listener (Kea 3)."""

import asyncio
import ipaddress
import re
import socket
import time
from typing import Any

import httpx

from .base import Collector, http_client

ASSIGNED_RE = re.compile(r"^subnet\[(\d+)\]\.assigned-addresses$")
TOTAL_RE = re.compile(r"^subnet\[(\d+)\]\.total-addresses$")


class KeaClient:
	"""Same command shape as KeaNexus's kea.py: no "service" key, since Kea 3's
	dhcp4 listener rejects forwarding."""

	def __init__(self, url: str, username: str = "", password: str | None = None):
		auth = httpx.BasicAuth(username, password or "") if username else None
		self.http = http_client(url)
		self.auth = auth

	async def close(self) -> None:
		await self.http.aclose()

	async def call(self, command: str, arguments: dict | None = None) -> dict[str, Any]:
		body: dict[str, Any] = {"command": command}
		if arguments:
			body["arguments"] = arguments
		if self.auth:
			r = await self.http.post("/", json=body, auth=self.auth)
		else:
			r = await self.http.post("/", json=body)
		r.raise_for_status()
		data = r.json()
		resp = data[0] if isinstance(data, list) else data
		if resp.get("result") not in (0, 3):  # 3 = empty
			raise RuntimeError(f"kea {command}: {resp.get('text')}")
		return resp.get("arguments") or {}


def latest(samples: Any) -> float:
	"""Kea statistics are [[value, timestamp], ...], newest first."""
	if isinstance(samples, list) and samples and isinstance(samples[0], list):
		return float(samples[0][0])
	return 0.0


def summarize(stats: dict[str, Any]) -> dict:
	assigned: dict[str, float] = {}
	totals: dict[str, float] = {}
	for key, samples in stats.items():
		if m := ASSIGNED_RE.match(key):
			assigned[m.group(1)] = latest(samples)
		elif m := TOTAL_RE.match(key):
			totals[m.group(1)] = latest(samples)
	leases = int(sum(assigned.values()))
	total = int(sum(totals.values()))
	return {
		"leases": leases,
		"pool_size": total,
		"utilization": round(leases / total * 100) if total else None,
		"subnets": {
			sid: {"assigned": int(v), "total": int(totals.get(sid, 0))}
			for sid, v in assigned.items()
		},
	}


# ---- presence ----
# Kea lease states: 0 = default (active), 1 = declined, 2 = expired-reclaimed.
LEASE_ACTIVE = 0


def lease_presence(lease: dict, now: float, grace: int) -> dict:
	"""One lease -> {here, seen_s, ip}.

	cltt (client last transmission time) moves whenever the phone renews, which it
	does at half the lease lifetime (T1) while it is on the network. So a phone that
	has not been heard from for longer than valid_lft / 2 + grace has left.
	"""
	seen = max(0, int(now - float(lease.get("cltt") or 0)))
	limit = int(lease.get("valid-lft") or 0) // 2 + grace
	here = lease.get("state", LEASE_ACTIVE) == LEASE_ACTIVE and seen <= limit
	return {"here": here, "seen_s": seen, "ip": lease.get("ip-address")}


# iPhones stop answering ping seconds after the screen locks. A few UDP packets to
# 5353 (mDNS) wake the Wi-Fi briefly, so knock first, then ping. A reply proves the
# phone is here; silence proves nothing (deep sleep), so it falls back to the lease.
KNOCK_PORT = 5353
PING_TRIES = 3


def _knock(ip: str) -> None:
	with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
		for _ in range(5):
			s.sendto(b"\x00", (ip, KNOCK_PORT))
			time.sleep(0.1)


async def ping_host(ip: str) -> bool | None:
	"""True if the host answers ICMP echo (after a knock), False if not, None if we can't ping."""
	try:
		ip = str(ipaddress.IPv4Address(ip))  # only a real address ever reaches the command line
		await asyncio.to_thread(_knock, ip)
		for _ in range(PING_TRIES):
			proc = await asyncio.create_subprocess_exec(
				"ping",
				"-c",
				"1",
				"-W",
				"1",
				ip,
				stdout=asyncio.subprocess.DEVNULL,
				stderr=asyncio.subprocess.DEVNULL,
			)
			code = await proc.wait()
			if code == 0:
				return True
			if code != 1:  # iputils: 1 = no reply; 2+ = error (e.g. no ICMP permission)
				return None
			await asyncio.sleep(0.5)
		return False
	except (FileNotFoundError, PermissionError, OSError, ValueError):
		return None  # no ping binary / no ICMP permission / bad address: lease decides


# Verdicts, strongest first. is_home() maps them to True / None / False.
HOME, PROBABLY, AWAY = "home", "probably", "away"


async def leases(client: "KeaClient", macs: list[str], grace: int) -> dict:
	"""{devices, error}: each listed phone's freshest lease. Asks Kea only; never touches the phone.

	This runs every poll. Pinging is left to check_presence(), on demand, because the
	5353 knock wakes the phone's Wi-Fi radio and would cost battery if done all day.
	"""
	now = time.time()
	devices = []
	try:
		for mac in macs:
			mac = mac.strip().lower()
			args = await client.call("lease4-get-by-hw-address", {"hw-address": mac})
			best = None
			for lease in args.get("leases") or []:
				p = lease_presence(lease, now, grace)
				if best is None or (p["here"], -p["seen_s"]) > (best["here"], -best["seen_s"]):
					best = p
			devices.append({"mac": mac, **(best or {"here": False, "seen_s": None, "ip": None})})
	except Exception as exc:  # noqa: BLE001 - e.g. lease_cmds hook not loaded: presence unknown, counts still fine
		return {"devices": devices, "error": f"{type(exc).__name__}: {exc}", "ts": now}
	return {"devices": devices, "error": None, "ts": now}


def _unknown(reason: str) -> dict:
	return {"state": None, "home": None, "devices": [], "reason": reason}


async def check_presence(app) -> dict:
	"""Is the owner home right now? Pings the phones (after a knock) using their lease IPs.

	Per phone: answers ping -> home; silent but renewed its lease recently -> probably
	(asleep on the nightstand looks like this); otherwise -> away. The best phone wins.
	`home` is True / None / False for home / probably / away (or unknown), so callers
	that treat None as "can't tell" do the safe thing (the reminder speaks and emails).
	Called when a reminder fires and from the console's Test presence button only.
	"""
	cfg = app.config.kea
	if not (cfg.enabled and cfg.presence_macs):
		return _unknown("no presence phones set")
	row = app.store.source("kea") or {}
	data = row.get("data") or {}
	cached = data.get("presence")
	if not cached:
		return _unknown("Kea has not reported leases yet")
	if time.time() - (row.get("last_ok") or 0) > 5 * max(cfg.interval_seconds, 15):
		return _unknown("Kea lease data is stale")
	if cached.get("error"):
		return _unknown(cached["error"])
	devices = []
	for d in cached.get("devices") or []:
		pinged = await ping_host(d["ip"]) if d.get("ip") else None
		state = HOME if pinged else PROBABLY if d.get("here") else AWAY
		devices.append({**d, "ping": pinged, "state": state})
	states = {d["state"] for d in devices}
	state = HOME if HOME in states else PROBABLY if PROBABLY in states else AWAY
	result = {
		"state": state,
		"home": {HOME: True, PROBABLY: None, AWAY: False}[state],
		"devices": devices,
		"reason": None,
	}
	app.store.put("presence_last", {**result, "ts": time.time()})  # for the console and debugging
	return result


async def is_home(app) -> bool | None:
	"""True (phone answered), False (no live lease), None (probably home, or can't tell)."""
	return (await check_presence(app))["home"]


class KeaCollector(Collector):
	name = "kea"

	@property
	def interval(self) -> int:
		return self.app.config.kea.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.kea.enabled

	async def collect(self) -> dict:
		cfg = self.app.config.kea
		client = KeaClient(cfg.url, cfg.username, self.app.secret("kea_password"))
		try:
			stats = await client.call("statistic-get-all")
			data = summarize(stats)
			if cfg.presence_macs:
				data["presence"] = await leases(
					client, cfg.presence_macs, cfg.presence_grace_seconds
				)
		finally:
			await client.close()
		return data
