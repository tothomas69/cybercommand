"""Homelab health watch: failed Proxmox backups, storage filling up, degraded RAID
and failing drives.

Every `devices.health_interval_seconds` this reads each Proxmox device's vzdump
tasks from the last `backup_lookback_hours` and each node_exporter device's
smartctl_exporter page (`smart_url`), and checks every storage pool and RAID array
the devices collector already reads (Proxmox pools, NAS volumes, md arrays).

Issues carry a level:
- alert: a backup job that failed, a pool at `storage_alert_pct`, a NAS RAID array
  that is degraded (a drive failed or dropped out) or inactive, or a drive that is
  failing (SMART verdict failed, pending/uncorrectable sectors, logged I/O errors).
  The orb turns amber and the owner gets one incident email (infrawatch.py), again
  whenever a drive's error counts grow.
- warn: a backup that finished with warnings, a pool at `storage_warn_pct`, an array
  rebuilding/resyncing, a drive with reallocated sectors, CRC errors (a bay or cable
  problem), a SATA link below its max speed or running hot, or drive checks that
  can't be read. It goes in the morning brief, the daily report and the footer, but
  the orb stays calm.

Everything clears by itself: a backup issue when a later run of the same job
succeeds (or the failure ages out of the lookback), a storage issue when the pool
drops back under the line, an array issue when every member is active again, a drive
issue when the drive is replaced (it has a new serial).
"""

import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .. import alertacks
from .base import Collector
from .devices import read_smart
from .shares import probe_storages

INFRA_ISSUES_KEY = "infra_issues"
ERROR_LINES = 5


async def read_backups(dev, secret: str, since: int) -> list[dict]:
	"""The latest finished vzdump task per node and guest (or per whole-job run)."""
	headers = {"Authorization": f"PVEAPIToken={dev.proxmox_token_id}={secret}"}
	async with httpx.AsyncClient(
		base_url=dev.url.rstrip("/"), headers=headers, verify=dev.verify_tls, timeout=15
	) as http:
		r = await http.get("/api2/json/nodes")
		r.raise_for_status()
		nodes = [n["node"] for n in r.json()["data"] if n.get("status", "online") == "online"]
		latest: dict[tuple[str, str], dict] = {}
		running: list[dict] = []
		for node in nodes:
			r = await http.get(
				f"/api2/json/nodes/{node}/tasks",
				params={"typefilter": "vzdump", "since": since, "limit": 200, "source": "all"},
			)
			r.raise_for_status()
			for t in r.json().get("data", []):
				key = (node, str(t.get("id") or ""))
				if not t.get("endtime") or not t.get("status"):
					# Still running: remembered separately, so a hung run can be flagged.
					running.append(
						{
							"node": node,
							"guest": key[1],
							"upid": t.get("upid", ""),
							"start": t["starttime"],
						}
					)
					continue
				if key not in latest or t["starttime"] > latest[key]["start"]:
					latest[key] = {
						"node": node,
						"guest": str(t.get("id") or ""),
						"upid": t.get("upid", ""),
						"start": t["starttime"],
						"end": t["endtime"],
						"status": t["status"],
					}
		for b in latest.values():
			if b["status"] != "OK":
				b["errors"] = await _error_lines(http, b["node"], b["upid"])
	done = sorted(latest.values(), key=lambda b: (b["node"], b["guest"]))
	return done + [{**r, "status": "RUNNING"} for r in running]


async def read_guests(dev, secret: str) -> list[dict]:
	"""Every LXC and VM on each online node: status, lock and whether it starts on boot.

	onboot comes from each guest's config (the list call doesn't carry it), so this is
	one extra call per guest: fine every few minutes, not every HUD poll."""
	headers = {"Authorization": f"PVEAPIToken={dev.proxmox_token_id}={secret}"}
	out: list[dict] = []
	async with httpx.AsyncClient(
		base_url=dev.url.rstrip("/"), headers=headers, verify=dev.verify_tls, timeout=15
	) as http:
		r = await http.get("/api2/json/nodes")
		r.raise_for_status()
		nodes = [n["node"] for n in r.json()["data"] if n.get("status", "online") == "online"]
		for node in nodes:
			for kind in ("lxc", "qemu"):
				r = await http.get(f"/api2/json/nodes/{node}/{kind}")
				r.raise_for_status()
				for g in r.json().get("data", []):
					if g.get("template"):
						continue  # templates never run
					vmid = g.get("vmid")
					c = await http.get(f"/api2/json/nodes/{node}/{kind}/{vmid}/config")
					conf = c.json().get("data", {}) if c.status_code == 200 else {}
					out.append(
						{
							"node": node,
							"kind": kind,
							"id": str(vmid),
							"name": g.get("name") or conf.get("hostname") or str(vmid),
							"status": g.get("status"),
							# The list call reports a lock too; config is the source of truth.
							"lock": conf.get("lock") or g.get("lock") or None,
							"onboot": str(conf.get("onboot", "0")) == "1",
						}
					)
	return sorted(out, key=lambda g: (g["node"], int(g["id"]) if g["id"].isdigit() else 0))


async def read_storage_config(dev, secret: str) -> list[dict]:
	"""Proxmox's storage definitions (/storage: config only, never touches a mount)."""
	headers = {"Authorization": f"PVEAPIToken={dev.proxmox_token_id}={secret}"}
	async with httpx.AsyncClient(
		base_url=dev.url.rstrip("/"), headers=headers, verify=dev.verify_tls, timeout=10
	) as http:
		r = await http.get("/api2/json/storage")
		r.raise_for_status()
		return r.json().get("data", [])


async def _error_lines(http: httpx.AsyncClient, node: str, upid: str) -> list[str]:
	"""The task log's ERROR/WARN lines, the evidence for the email."""
	try:
		r = await http.get(
			f"/api2/json/nodes/{node}/tasks/{quote(upid, safe='')}/log", params={"limit": 2000}
		)
		r.raise_for_status()
	except httpx.HTTPError:
		return []
	lines = [(row.get("t") or "") for row in r.json().get("data", [])]
	hits = [ln for ln in lines if "ERROR" in ln or "WARN" in ln]
	return [ln[:240] for ln in hits[:ERROR_LINES]]


def _clock(ts: float, tz: str) -> str:
	try:
		zone = ZoneInfo(tz)
	except Exception:  # noqa: BLE001 - a bad timezone setting shouldn't hide the issue
		zone = UTC
	return datetime.fromtimestamp(ts, zone).strftime("%a %H:%M")


def health_issues(data: dict, devices: dict | None, cfg: Any, tz: str) -> dict[str, dict]:
	"""Backup and storage issues, keyed so the same problem keeps the same key."""
	out: dict[str, dict] = {}

	def add(key: str, level: str, source: str, message: str, **extra: Any) -> None:
		out[key] = {"key": key, "level": level, "source": source, "message": message, **extra}

	stuck_after = getattr(cfg, "backup_stuck_hours", 4) * 3600
	for label, backups in (data.get("backups") or {}).items():
		for b in backups:
			if b["status"] == "OK":
				continue
			if b["status"] == "RUNNING":
				hours = (time.time() - b["start"]) / 3600
				if hours * 3600 >= stuck_after:
					who = f"guest {b['guest']}" if b["guest"] else "the backup job"
					add(
						f"backup-stuck:{b['node']}:{b['guest'] or 'job'}",
						"alert",
						"proxmox",
						f"Proxmox backup of {who} on {b['node']} has been running "
						f"{hours:.0f} h (since {_clock(b['start'], tz)}): it's probably stuck on "
						"its backup storage, and the guest stays locked until it ends",
						device=label,
						upid=b["upid"],
					)
				continue
			who = f"guest {b['guest']}" if b["guest"] else "all guests in the job"
			when = _clock(b["end"], tz)
			warned = b["status"].upper().startswith("WARNINGS")
			add(
				f"backup:{b['node']}:{b['guest'] or 'job'}",
				"warn" if warned else "alert",
				"proxmox",
				f"Proxmox backup on {b['node']} ({who}) "
				+ (f"finished with {b['status'].lower()}" if warned else f"failed: {b['status']}")
				+ f", {when}",
				device=label,
				upid=b["upid"],
				errors=b.get("errors") or [],
			)
	for side in (devices or {}).values():
		if not isinstance(side, dict) or not side.get("ok"):
			continue
		for st in side.get("storages") or []:
			pct = st.get("used_pct")
			if pct is None or pct < cfg.storage_warn_pct:
				continue
			level = "alert" if pct >= cfg.storage_alert_pct else "warn"
			add(
				f"storage:{side.get('label')}:{st.get('name')}",
				level,
				"proxmox" if side.get("kind") == "proxmox" else "storage",
				f"{side.get('label')} storage {st.get('name')} is {pct}% full"
				f" ({st.get('used_gb')} of {st.get('size_gb')} GB)",
				pct=pct,
			)
		for arr in side.get("arrays") or []:
			_array_issue(add, side.get("label"), arr)
	for label, disks in (data.get("disks") or {}).items():
		for d in disks:
			_disk_issue(add, label, d, cfg.disk_temp_warn_c)
	# Guests: one that should be running (starts on boot) but isn't, and a lock left
	# behind by a backup that's no longer running (e.g. 'lock: snapshot' from a vzdump
	# that hung on a dead NFS share keeps the guest from starting).
	for label, guests in (data.get("guests") or {}).items():
		running = [
			b for b in (data.get("backups") or {}).get(label, []) if b.get("status") == "RUNNING"
		]
		running_backups = {b["guest"] for b in running if b["guest"]}
		# A scheduled job backing up several guests is ONE vzdump task with no guest id;
		# it locks each guest in turn. Any such task on a node covers all its guests
		# (12-05: every LXC's normal 'backup' lock was reported as a cut-off backup).
		job_nodes = {b["node"] for b in running if not b["guest"]}
		for g in guests:
			who = f"{g['kind'].upper()} {g['id']} ({g['name']}) on {g['node']}"
			if g["onboot"] and g["status"] != "running":
				why = f", locked ({g['lock']})" if g.get("lock") else ""
				add(
					f"guest:{g['node']}:{g['id']}",
					"alert",
					"proxmox",
					f"Proxmox {who} is {g['status']}{why}, but it's set to start on boot",
					device=label,
				)
			lock = g.get("lock")
			backing_up = g["id"] in running_backups or g["node"] in job_nodes
			if lock in ("backup", "snapshot", "snapshot-delete") and not backing_up:
				add(
					f"guest-lock:{g['node']}:{g['id']}",
					"warn" if g["status"] == "running" else "alert",
					"proxmox",
					f"Proxmox {who} is still locked ({lock}) with no backup running: a "
					f"backup was cut off. Check its snapshots, then `pct unlock {g['id']}`",
					device=label,
				)
	# Network shares Proxmox mounts: a dead one freezes the API and hangs backups.
	for label, shares in (data.get("shares") or {}).items():
		for sh in shares:
			where = f"{sh['server']}:{sh['export']}" if sh.get("export") else sh["server"]
			name = f"{sh['type'].upper()} storage {sh['storage']} ({where})"
			if sh.get("disabled"):
				add(
					f"share-disabled:{label}:{sh['storage']}",
					"warn",
					"proxmox",
					f"{label} {name} is disabled, so nothing (backups included) can use it. "
					f"Re-enable it with `pvesm set {sh['storage']} --disable 0` once it's healthy",
					device=label,
				)
			elif sh.get("error"):
				add(
					f"share:{label}:{sh['storage']}",
					"alert",
					"proxmox",
					f"{label} {name} isn't answering ({sh['error']}). A dead share freezes the "
					f"Proxmox API and hangs backups: if it doesn't recover, run "
					f"`pvesm set {sh['storage']} --disable 1`",
					device=label,
				)
	for label, err in (data.get("guest_errors") or {}).items():
		add(
			f"guest-read:{label}",
			"warn",
			"proxmox",
			f"{label} guests can't be checked, so a stopped LXC or VM wouldn't be caught ({err})",
		)
	for label, err in (data.get("errors") or {}).items():
		add(
			f"backup-read:{label}",
			"warn",
			"proxmox",
			f"{label} backups can't be checked, so a failed or stuck backup wouldn't be "
			f"caught ({err})",
		)
	for label, err in (data.get("smart_errors") or {}).items():
		add(
			f"smart:{label}:unreachable",
			"warn",
			"storage",
			f"{label} drive health can't be read, so failing drives won't be caught ({err})",
		)
	return out


def _disk_issue(add, label: str, d: dict, temp_warn: int) -> None:
	"""One issue per unhealthy drive, listing every reason; the worst sets the level."""
	alerts, warns = [], []
	if d.get("smart_ok") is False:
		alerts.append("SMART says it is failing")
	if d.get("pending"):
		alerts.append(f"{d['pending']} sectors pending (unreadable)")
	if d.get("uncorrectable"):
		alerts.append(f"{d['uncorrectable']} uncorrectable sectors")
	if d.get("io_errors"):
		alerts.append(f"{d['io_errors']} read/write errors logged")
	if d.get("reallocated"):
		warns.append(f"{d['reallocated']} sectors reallocated")
	if d.get("crc_errors"):
		warns.append(f"{d['crc_errors']} link (CRC) errors: reseat it or try another bay")
	now, top = d.get("link_gbps"), d.get("link_max_gbps")
	if now and top and now < top:
		warns.append(f"link running at {now:g} of {top:g} Gb/s")
	if d.get("temp_c") is not None and d["temp_c"] >= temp_warn:
		warns.append(f"{d['temp_c']} °C")
	if not (alerts or warns):
		return
	# Name it the way TOS shows it: model and serial, plus the Linux device.
	serial = d.get("serial") or ""
	who = " ".join(p for p in (d.get("model"), f"S/N …{serial[-6:]}" if serial else "") if p)
	name = f"{label} drive {d['device']}" + (f" ({who})" if who else "")
	advice = ". Replace it." if alerts else ""
	# Growing error counts re-announce the issue (same mechanism as a new failed backup
	# run); temperature and link speed move around, so they're left out.
	counts = "/".join(
		str(d.get(k) or 0)
		for k in ("io_errors", "pending", "uncorrectable", "reallocated", "crc_errors")
	)
	add(
		f"disk:{label}:{serial or d['device']}",
		"alert" if alerts else "warn",
		"storage",
		f"{name}: {', '.join(alerts + warns)}{advice}",
		upid=f"{'alert' if alerts else 'warn'}:{counts}",
		device=d["device"],
	)


# md states that mean the array is copying or checking data right now, as the owner reads them.
REBUILDING = {"recovering": "rebuilding", "resync": "resyncing", "check": "running a check"}


def _array_issue(add, label: str | None, arr: dict) -> None:
	"""One issue per unhealthy md array; a degraded array outranks a rebuild."""
	where = f"{arr['volume']} ({arr['name']})" if arr.get("volume") else arr["name"]
	key = f"raid:{label}:{arr['name']}"
	counts = f"{arr.get('active')} of {arr.get('required')} drives active"
	if arr.get("failed"):
		counts += f", {arr['failed']} failed"
	state = arr.get("state")
	if state == "inactive":
		add(
			key,
			"alert",
			"storage",
			f"{label} RAID {where} is inactive ({counts})",
			array=arr["name"],
		)
	elif arr.get("degraded"):
		doing = ", rebuilding" if state in REBUILDING else ""
		add(
			key,
			"alert",
			"storage",
			f"{label} RAID {where} is degraded: {counts}{doing}. Replace the failed drive.",
			array=arr["name"],
		)
	elif state in REBUILDING:
		add(
			key,
			"warn",
			"storage",
			f"{label} RAID {where} is {REBUILDING[state]}",
			array=arr["name"],
		)


# ---- devices, Portainer and data sources ----------------------------------------
#
# Turns failures that would otherwise show only on the HUD (a Proxmox API timing out,
# a whole Portainer environment down, containers stopped, a collector failing) into
# infra_issues like any backup or pool, so they reach the orb, the owner's email and
# the daily report.

FAIL_SINCE_KEY = "health_fail_since"  # {issue-ish key: first ts seen failing}

# Sources that are allowed to be missing or idle without anyone being told.
QUIET_SOURCES = {"weather", "demo", "health"}


def source_enabled(config: Any, name: str) -> bool:
	"""False when a collector's own settings section is switched off.

	A disabled collector just stops running: its last row (often a failure) stays in
	the store for good. Without this, a switched-off Prometheus kept raising
	`source:prometheus` and `target:*` from that frozen row forever."""
	section = getattr(config, name, None) if config is not None else None
	return getattr(section, "enabled", True) is not False


def device_problem(error: str | None) -> tuple[str, str] | None:
	"""(short HUD word, plain sentence) for a device side's error, or None if not a fault."""
	err = error or ""
	if not err or err == "off" or "not set" in err.lower():
		return None  # switched off or not configured: not a failure
	if err.startswith(("ReadTimeout", "WriteTimeout", "PoolTimeout")):
		return "API TIMEOUT", "is reachable but its API isn't answering (timed out)"
	if err.startswith(("ConnectTimeout", "ConnectError")):
		return "OFFLINE", "can't be reached on the network"
	if "401" in err or "403" in err:
		return "AUTH", "rejected our login token"
	return "ERROR", "returned an error"


def platform_issues(
	devices: dict | None,
	portainer: dict | None,
	sources: dict[str, dict],
	fail_since: dict[str, float],
	grace: int,
	now: float,
	config: Any = None,
) -> dict[str, dict]:
	"""Device, Portainer environment/stack and data-source issues. `fail_since` is
	updated in place: a fault becomes an issue only after `grace` seconds."""
	out: dict[str, dict] = {}
	seen: set[str] = set()
	# Rows from switched-off collectors are frozen in time: not news, and not current data.
	sources = {n: r for n, r in sources.items() if source_enabled(config, n)}

	def lasting(key: str) -> float | None:
		"""Seconds this fault has lasted, or None while it's still inside the grace."""
		seen.add(key)
		first = fail_since.setdefault(key, now)
		return now - first if now - first >= grace else None

	def add(key: str, level: str, source: str, message: str, **extra: Any) -> None:
		out[key] = {"key": key, "level": level, "source": source, "message": message, **extra}

	for side in (devices or {}).values():
		if not isinstance(side, dict) or side.get("ok"):
			continue
		prob = device_problem(side.get("error"))
		if not prob:
			continue
		label = side.get("label") or "device"
		key = f"device:{label}"
		if (secs := lasting(key)) is not None:
			add(
				key,
				"alert",
				"proxmox" if side.get("kind") == "proxmox" else "storage",
				f"{label} {prob[1]} for {_dur(secs)} ({side.get('error')})",
				hud=prob[0],
			)

	data = portainer or {}
	errors = data.get("env_errors") or {}
	for env in data.get("environments") or []:
		name = env.get("name")
		if env.get("up") and name not in errors:
			continue
		key = f"env:{name}"
		if (secs := lasting(key)) is None:
			continue
		lost = [
			c["name"]
			for s in data.get("stacks") or []
			if s.get("environment") == name
			for c in s.get("containers") or []
		]
		known = f"; last seen running {len(lost)}: {', '.join(lost[:8])}" if lost else ""
		add(
			key,
			"alert",
			"portainer",
			f"Portainer can't reach environment {name} for {_dur(secs)}: "
			f"{errors.get(name) or env.get('status')}{known}",
		)
	for st in data.get("stacks") or []:
		if st.get("state") not in ("PARTIAL", "STOPPED"):
			continue
		stopped = [c["name"] for c in st.get("containers") or [] if c.get("health") == "stopped"]
		total = sum(1 for c in st.get("containers") or [] if c.get("health") != "completed")
		if not stopped and st.get("state") == "STOPPED":
			msg = f"Stack {st['name']} is stopped in Portainer"
		else:
			msg = (
				f"{st['name']}: {len(stopped)} of {total} containers stopped ({', '.join(stopped)})"
			)
		# A stop is usually on purpose (maintenance), so it's a warning, never auto-fixed.
		# The key carries the names, so stopping one more is news again.
		add(f"stopped:{st['name']}", "warn", "portainer", msg, upid=",".join(sorted(stopped)))

	for name, row in sources.items():
		if row.get("ok") or name in QUIET_SOURCES:
			continue
		key = f"source:{name}"
		if (secs := lasting(key)) is None:
			continue
		add(
			key,
			"warn",
			"cybercommand",
			f"The {name} data source has been failing for {_dur(secs)}, so its checks "
			f"aren't running ({(row.get('error') or 'no detail')[:160]})",
		)

	if config is not None:
		_service_issues(add, lasting, sources, config)

	for key in [k for k in fail_since if k not in seen]:
		del fail_since[key]  # recovered: the next failure starts a fresh grace
	return out


def _service_issues(add, lasting, sources: dict[str, dict], config: Any) -> None:
	"""Prometheus targets, the NVR in the daytime, *arr disks and Kea pools: data the
	collectors already read but that never became an issue."""

	def data(name: str) -> dict:
		return (sources.get(name) or {}).get("data") or {}

	for t in data("prometheus").get("down_targets") or []:
		key = f"target:{t['job']}:{t['instance']}"
		if (secs := lasting(key)) is not None:
			add(
				key,
				"warn",
				"prometheus",
				f"Prometheus can't scrape {t['job']} on {t['instance']} ({_dur(secs)}): "
				"its metrics (and HUD gauges fed by it) are missing",
			)

	nvr = data("reolink")
	for cam in nvr.get("cameras") or []:
		if cam.get("online") is False:
			key = f"camera:{cam.get('channel')}"
			if (secs := lasting(key)) is not None:
				add(
					key,
					"warn",
					"reolink",
					f"Camera {cam.get('name') or cam.get('channel')} has been offline for "
					f"{_dur(secs)}, so it isn't recording",
				)
	for i, hdd in enumerate(nvr.get("hdd") or []):
		if hdd.get("available") is False:
			add(
				f"nvr-hdd:{i}",
				"alert",
				"reolink",
				f"NVR disk {i} isn't mounted: nothing is being recorded",
			)

	warn, alert = config.devices.storage_warn_pct, config.devices.storage_alert_pct
	media = data("media")
	for kind, app_name in (("tv", "Sonarr"), ("movie", "Radarr")):
		for d in (media.get(kind) or {}).get("disks") or []:
			total, free = d.get("total_gb") or 0, d.get("free_gb") or 0
			if total < 50:  # tiny system mounts (/config, tmpfs) aren't the library
				continue
			used = round((total - free) / total * 100)
			if used >= warn:
				add(
					f"arr-disk:{kind}:{d.get('path')}",
					"alert" if used >= alert else "warn",
					"media",
					f"{app_name} sees {d.get('path')} {used}% full ({free} GB free of "
					f"{total} GB): downloads stop when it fills",
					pct=used,
				)

	kcfg_kuma = getattr(config, "kuma", None)
	kuma = data("kuma") if kcfg_kuma is not None and kcfg_kuma.enabled else {}
	for mon in kuma.get("monitors") or []:
		mid = mon.get("id") or mon.get("name")
		if mon.get("status") == "down":
			key = f"kuma:{mid}"
			# Kuma already retried before calling it down; our grace stops one blip paging the owner.
			if (secs := lasting(key)) is not None:
				add(
					key,
					"alert",
					"kuma",
					f"Uptime Kuma: {mon.get('name')} has been down for {_dur(secs)}"
					+ (f" ({mon.get('target')})" if mon.get("target") else ""),
				)
		days = mon.get("cert_days")
		if mon.get("cert_valid") is False:
			add(
				f"kuma-cert:{mid}",
				"alert",
				"kuma",
				f"Uptime Kuma: {mon.get('name')}'s TLS certificate is invalid",
			)
		elif days is not None and 0 <= days <= kcfg_kuma.cert_warn_days:
			add(
				f"kuma-cert:{mid}",
				"warn",
				"kuma",
				f"Uptime Kuma: {mon.get('name')}'s TLS certificate expires in {days} day"
				+ ("s" if days != 1 else ""),
			)

	kea = data("kea")
	kcfg = config.kea
	for sid, sub in (kea.get("subnets") or {}).items():
		total = sub.get("total") or 0
		if not total:
			continue
		used = round(sub.get("assigned", 0) / total * 100)
		if used >= kcfg.pool_warn_pct:
			add(
				f"dhcp-pool:{sid}",
				"alert" if used >= kcfg.pool_alert_pct else "warn",
				"kea",
				f"DHCP subnet {sid} is {used}% used ({sub.get('assigned')} of {total} "
				"addresses): new devices won't get an address when it's full",
				pct=used,
			)


def _dur(secs: float) -> str:
	m = int(secs // 60)
	return f"{m // 60} h {m % 60} min" if m >= 60 else f"{max(m, 1)} min"


class HealthCollector(Collector):
	name = "health"

	@property
	def interval(self) -> int:
		return self.app.config.devices.health_interval_seconds

	@property
	def enabled(self) -> bool:
		d = self.app.config.devices
		return d.enabled and d.health_enabled

	def _proxmox(self) -> list:
		d = self.app.config.devices
		return [
			dev
			for dev in (d.left, d.right)
			if dev.kind == "proxmox" and dev.url and dev.proxmox_token_id
		]

	def _smart(self) -> list:
		d = self.app.config.devices
		return [dev for dev in (d.left, d.right) if dev.kind == "node_exporter" and dev.smart_url]

	async def collect(self) -> dict:
		since = int(time.time() - self.app.config.devices.backup_lookback_hours * 3600)
		secret = self.app.secret("proxmox_token_secret")
		out: dict[str, Any] = {"backups": {}, "errors": {}, "disks": {}, "smart_errors": {}}
		out["guests"] = {}
		for dev in self._proxmox() if secret else []:
			try:
				out["backups"][dev.label] = await read_backups(dev, secret, since)
			except Exception as exc:  # noqa: BLE001 - the storage check still runs
				out["errors"][dev.label] = f"{type(exc).__name__}: {exc}"[:200]
			try:
				out.setdefault("shares", {})[dev.label] = await probe_storages(
					await read_storage_config(dev, secret)
				)
			except Exception as exc:  # noqa: BLE001 - the config read itself failed
				out.setdefault("share_errors", {})[dev.label] = f"{type(exc).__name__}: {exc}"[:200]
			try:
				out["guests"][dev.label] = await read_guests(dev, secret)
			except Exception as exc:  # noqa: BLE001 - reported as its own warning below
				out.setdefault("guest_errors", {})[dev.label] = f"{type(exc).__name__}: {exc}"[:200]
		for dev in self._smart():
			try:
				out["disks"][dev.label] = await read_smart(dev)
			except Exception as exc:  # noqa: BLE001 - shown as its own warning
				out["smart_errors"][dev.label] = f"{type(exc).__name__}: {exc}"[:200]
		# Read failures are reported as issues (backup-read:*, smart:*) rather than raised:
		# raising skipped after(), so a dead Proxmox API produced no issue at all.
		return out

	async def after(self, data: dict) -> None:
		"""Store the current issues; announce new or worse ones, and cleared ones."""
		devices = (self.app.store.source("devices") or {}).get("data")
		cfg = self.app.config.devices
		now_issues = health_issues(data, devices, cfg, self.app.config.general.timezone)
		fail_since = self.app.store.get(FAIL_SINCE_KEY) or {}
		now_issues.update(
			platform_issues(
				devices,
				(self.app.store.source("portainer") or {}).get("data"),
				self.app.store.sources(),
				fail_since,
				cfg.down_grace_seconds,
				time.time(),
				self.app.config,
			)
		)
		self.app.store.put(FAIL_SINCE_KEY, fail_since)
		before = {i["key"]: i for i in self.app.store.get(INFRA_ISSUES_KEY, [])}
		new = []
		for key, issue in now_issues.items():
			old = before.get(key)
			issue["since"] = old["since"] if old else time.time()
			# A new failed run (another upid) or warn becoming alert is news again.
			if (
				not old
				or old.get("upid") != issue.get("upid")
				or (old["level"] == "warn" and issue["level"] == "alert")
			):
				new.append(issue)
		cleared = [i for k, i in before.items() if k not in now_issues]
		self.app.store.put(INFRA_ISSUES_KEY, list(now_issues.values()))
		# Cleared, or news again (new failed run, warn -> alert): an owner's ack no longer holds.
		alertacks.drop(self.app, "infra", [i["key"] for i in cleared + new])
		if new:
			self.app.bus.publish("infra_issue", issues=new)
		if cleared:
			self.app.bus.publish("infra_recovered", issues=cleared)
