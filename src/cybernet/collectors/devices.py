"""Physical devices around the orb: one on the left, one on the right.

Each side reads either the Proxmox API or a node_exporter's /metrics page
directly (the NAS), so neither needs a Prometheus scrape job. Values are
percentages: cpu, memory, storage, network.
"""

import re
import time
from typing import Any

import httpx

from .base import Collector

# Label values may hold any character once escaped (folder names with } or "), so the
# label block is matched quote-aware rather than up to the first }.
METRIC_RE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{(?:[^}"]|"(?:[^"\\]|\\.)*")*\})?\s+([^\s]+)')
LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
PSEUDO_FS = {
	"tmpfs",
	"devtmpfs",
	"overlay",
	"squashfs",
	"ramfs",
	"proc",
	"sysfs",
	"nsfs",
	"cgroup",
	"cgroup2",
	"autofs",
	"fuse.lxcfs",
	"devpts",
	"mqueue",
	"tracefs",
	"debugfs",
	"securityfs",
	"pstore",
	"bpf",
}
VIRTUAL_NICS = re.compile(
	r"^(lo|veth.*|docker.*|br-.*|virbr.*|tap.*|fwbr.*|fwpr.*|fwln.*|vmbr\d+v.*)$"
)


def parse_prometheus_text(text: str) -> list[tuple[str, dict[str, str], float]]:
	samples = []
	for line in text.splitlines():
		if not line or line.startswith("#"):
			continue
		m = METRIC_RE.match(line)
		if not m:
			continue
		try:
			value = float(m.group(3))
		except ValueError:
			continue
		labels = {k: _unescape(v) for k, v in LABEL_RE.findall(m.group(2) or "")}
		samples.append((m.group(1), labels, value))
	return samples


def _unescape(value: str) -> str:
	return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), value)


# A NAS volume smaller than this is a system partition, not storage worth listing.
MIN_VOLUME_BYTES = 50e9
# Where a filesystem is also mounted under a system path (a btrfs volume showing up again
# as /home or /var/subvols/...), the other mountpoint is the one worth naming.
SYSTEM_MOUNT = re.compile(r"^/(home|var|boot|usr|opt|tmp|root|srv|etc|run)(/|$)")


def pct(part: float | None, whole: float | None) -> int | None:
	if part is None or not whole:
		return None
	return int(round(max(0.0, min(100.0, part / whole * 100))))


class NodeExporterReader:
	"""Turns two successive /metrics scrapes into CPU and network rates."""

	def __init__(self) -> None:
		self.prev: dict[str, Any] | None = None

	def read(self, text: str, storage_path: str, link_mbps: int) -> dict[str, Any]:
		samples = parse_prometheus_text(text)
		t = time.monotonic()
		idle = total = rx = tx = 0.0
		mem_total = mem_avail = None
		filesystems: dict[str, dict[str, Any]] = {}
		folders: dict[tuple[str, str], float] = {}
		folders_ts = None
		uptime = boot = None
		# Software RAID (mdadm) arrays from node_exporter's mdadm collector, keyed by md device.
		md: dict[str, dict[str, Any]] = {}
		md_dm: dict[str, str] = {}  # md array -> LVM volume name on it (folder-sizes sidecar)
		for name, labels, value in samples:
			if name == "node_cpu_seconds_total":
				total += value
				if labels.get("mode") in ("idle", "iowait"):
					idle += value
			elif name == "node_memory_MemTotal_bytes":
				mem_total = value
			elif name == "node_memory_MemAvailable_bytes":
				mem_avail = value
			elif name in ("node_filesystem_size_bytes", "node_filesystem_avail_bytes"):
				if labels.get("fstype") in PSEUDO_FS:
					continue
				fs = filesystems.setdefault(labels.get("mountpoint", "?"), {})
				fs["size" if name.endswith("size_bytes") else "avail"] = value
				fs["type"] = labels.get("fstype")
				fs["device"] = labels.get("device")
			elif name == "node_directory_size_bytes":
				# From the folder-sizes sidecar (deploy/nas) through the textfile collector.
				folders[(labels.get("volume", ""), labels.get("directory", "?"))] = value
			elif name == "node_directory_size_scan_timestamp_seconds":
				folders_ts = value
			elif name in ("node_network_receive_bytes_total", "node_network_transmit_bytes_total"):
				if VIRTUAL_NICS.match(labels.get("device", "")):
					continue
				if "receive" in name:
					rx += value
				else:
					tx += value
			elif name == "node_md_disks":
				# One sample per member state: active, failed, spare (recent node_exporters).
				arr = md.setdefault(labels.get("device", "?"), {})
				arr[labels.get("state", "?")] = int(value)
			elif name == "node_md_disks_required":
				md.setdefault(labels.get("device", "?"), {})["required"] = int(value)
			elif name == "node_md_volume_info":
				# TOS: /dev/mdN -> LVM -> /dev/mapper/vgN-lvN -> /VolumeN. The sidecar reads
				# /sys/block/dm-*/slaves so the array can be named by the volume the owner knows.
				if labels.get("md") and labels.get("dm_name"):
					md_dm[labels["md"]] = labels["dm_name"]
			elif name == "node_md_state":
				# Every possible state is listed; the one that is true has the value 1.
				if value == 1:
					md.setdefault(labels.get("device", "?"), {})["state"] = labels.get("state")
			elif name == "node_boot_time_seconds":
				boot = value
			elif name == "node_time_seconds":
				uptime = value
		cpu = net = net_in_bps = net_out_bps = None
		link_bps = max(1, link_mbps) * 1_000_000
		if self.prev:
			dt_total = total - self.prev["total"]
			if dt_total > 0:
				cpu = pct(dt_total - (idle - self.prev["idle"]), dt_total)
			dt = t - self.prev["t"]
			if dt > 0:
				# Byte counters -> bits/second per direction. max(0, ...) guards a counter
				# reset (NAS reboot), which would otherwise show as negative traffic.
				net_in_bps = int(max(0.0, rx - self.prev["rx"]) * 8 / dt)
				net_out_bps = int(max(0.0, tx - self.prev["tx"]) * 8 / dt)
				net = pct(net_in_bps + net_out_bps, link_bps)
		self.prev = {"t": t, "total": total, "idle": idle, "rx": rx, "tx": tx}

		# Storage: the chosen mount, else the largest real filesystem (the NAS's data volume).
		fs_items = [(mp, v) for mp, v in filesystems.items() if v.get("size")]
		chosen = None
		if storage_path:
			chosen = next(((mp, v) for mp, v in fs_items if mp == storage_path), None)
		if chosen is None and fs_items:
			chosen = max(fs_items, key=lambda kv: kv[1]["size"])
		storage = None
		storage_detail = None
		if chosen:
			mp, v = chosen
			used = v["size"] - v.get("avail", 0)
			storage = pct(used, v["size"])
			storage_detail = {
				"mount": mp,
				"used_gb": round(used / 1e9),
				"size_gb": round(v["size"] / 1e9),
			}
		return {
			"cpu": cpu,
			"memory": pct(
				(mem_total - mem_avail) if mem_total and mem_avail is not None else None, mem_total
			),
			"storage": storage,
			"network": net,
			# Same directional fields as the Proxmox reader, for the orb's network ring.
			"net_in_bps": net_in_bps,
			"net_out_bps": net_out_bps,
			"net_in_pct": pct(net_in_bps, link_bps) if net_in_bps is not None else None,
			"net_out_pct": pct(net_out_bps, link_bps) if net_out_bps is not None else None,
			"storage_detail": storage_detail,
			"uptime_s": int(uptime - boot) if uptime and boot else None,
			# Same shape as the Proxmox pools, for the HUD's storage screen.
			"storages": _volumes(fs_items, chosen),
			"folders": _folders(folders, filesystems, chosen),
			"folders_ts": folders_ts,
			# RAID arrays and the volume each one carries, for the health watch.
			"arrays": _arrays(md, filesystems, md_dm),
		}


def _volumes(fs_items: list, chosen) -> list[dict[str, Any]]:
	"""Data volumes by name, one per device; tiny system partitions are left out."""
	keep = [(mp, v) for mp, v in fs_items if v["size"] >= MIN_VOLUME_BYTES]
	if not keep and chosen:
		keep = [chosen]
	by_device: dict[Any, tuple[str, dict]] = {}
	for mp, v in keep:
		key = v.get("device") or mp
		if key not in by_device or _mount_rank(mp) < _mount_rank(by_device[key][0]):
			by_device[key] = (mp, v)
	out = []
	for mp, v in by_device.values():
		used = v["size"] - v.get("avail", 0)
		out.append(
			{
				"name": mp,
				"type": v.get("type"),
				"shared": False,
				"used_pct": pct(used, v["size"]),
				"used_gb": round(used / 1e9),
				"size_gb": round(v["size"] / 1e9),
			}
		)
	return sorted(out, key=lambda st: st["name"])


def _arrays(
	md: dict[str, dict[str, Any]],
	filesystems: dict[str, dict],
	md_dm: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
	"""Each md array with its member counts and the volume it holds.

	degraded is True when fewer members are active than the array needs, or any member
	is marked failed. A RAID 1 that lost a drive shows active 1 of required 2, even
	after md has removed the bad drive (it is then no longer counted as failed).
	"""
	out = []
	for dev, a in md.items():
		# Mounted straight on the array, or through LVM (/dev/mapper/<name> on it).
		devs = {f"/dev/{dev}"}
		if (md_dm or {}).get(dev):
			devs.add(f"/dev/mapper/{md_dm[dev]}")
		mounts = [mp for mp, fs in filesystems.items() if fs.get("device") in devs]
		volume = min(mounts, key=_mount_rank) if mounts else None
		active, required = a.get("active"), a.get("required")
		failed = a.get("failed", 0)
		out.append(
			{
				"name": dev,
				"volume": volume,
				"state": a.get("state"),
				"active": active,
				"required": required,
				"failed": failed,
				"spare": a.get("spare", 0),
				"degraded": bool(failed)
				or (active is not None and required is not None and active < required),
			}
		)
	return sorted(out, key=lambda x: x["name"])


def _mount_rank(mp: str) -> tuple:
	return (bool(SYSTEM_MOUNT.match(mp)), mp.count("/"), mp)


def _folders(
	folders: dict[tuple[str, str], float], filesystems: dict[str, dict], chosen
) -> list[dict[str, Any]]:
	"""Top-level folders, biggest first, each with its share of its volume's used space.

	The folder-sizes sidecar labels each folder with its volume (/Volume2); an older
	scan without the label belongs to the chosen storage mount.
	"""
	out = []
	for (volume, name), size in folders.items():
		vol = volume or (chosen[0] if chosen else "")
		fs = filesystems.get(vol) or {}
		used = fs["size"] - fs.get("avail", 0) if fs.get("size") else None
		out.append(
			{
				"volume": vol,
				"name": name,
				"used_gb": round(size / 1e9, 1),
				"share_pct": pct(size, used) if used else None,
			}
		)
	return sorted(out, key=lambda f: -f["used_gb"])


# SMART attributes worth watching, by smartctl's name, raw value.
SMART_ATTRS = {
	"Reallocated_Sector_Ct": "reallocated",
	"Current_Pending_Sector": "pending",
	"Offline_Uncorrectable": "uncorrectable",
	"UDMA_CRC_Error_Count": "crc_errors",
}


def parse_smart(text: str) -> list[dict[str, Any]]:
	"""smartctl_exporter's /metrics -> one record per drive, sorted by device name.

	Each record: device (sda), model, serial, smart_ok (False only when the drive's own
	SMART verdict is failed), the SMART_ATTRS raw counts, io_errors (the drive's ATA
	error log: read/write failures it reported), temp_c and the SATA link speed now vs
	max in Gb/s (a link running below max is a sign of a bad connection or a failing
	drive). Missing values stay None.
	"""
	disks: dict[str, dict[str, Any]] = {}

	def disk(labels: dict) -> dict[str, Any]:
		# Older exporters label /dev/sda, newer ones sda.
		dev = labels.get("device", "?").removeprefix("/dev/")
		return disks.setdefault(
			dev,
			{
				"device": dev,
				"model": None,
				"serial": None,
				"smart_ok": None,
				"io_errors": None,
				"temp_c": None,
				"link_gbps": None,
				"link_max_gbps": None,
			}
			| dict.fromkeys(SMART_ATTRS.values()),
		)

	for name, labels, value in parse_prometheus_text(text):
		if name == "smartctl_device":
			d = disk(labels)
			d["model"] = labels.get("model_name") or None
			d["serial"] = labels.get("serial_number") or None
		elif name == "smartctl_device_smart_status":
			disk(labels)["smart_ok"] = value == 1
		elif name == "smartctl_device_attribute":
			field = SMART_ATTRS.get(labels.get("attribute_name", ""))
			if field and labels.get("attribute_value_type") == "raw":
				disk(labels)[field] = int(value)
		elif name == "smartctl_device_error_log_count":
			# One sample per log type (summary, extended): the biggest is the true count.
			d = disk(labels)
			d["io_errors"] = max(d["io_errors"] or 0, int(value))
		elif name == "smartctl_device_temperature":
			if labels.get("temperature_type", "current") == "current":
				disk(labels)["temp_c"] = int(value)
		elif name == "smartctl_device_interface_speed":
			key = {"current": "link_gbps", "max": "link_max_gbps"}.get(labels.get("speed_type", ""))
			if key and value > 0:
				disk(labels)[key] = round(value / 1e9, 1)  # bits/s -> Gb/s
	return [disks[k] for k in sorted(disks)]


async def read_smart(dev) -> list[dict[str, Any]]:
	"""Fetch and parse a device's smartctl_exporter page (health.py, every few minutes:
	not the 15 s device loop, so the drives aren't queried constantly)."""
	# smartctl reads every drive: give it longer than the node_exporter scrape.
	async with httpx.AsyncClient(timeout=30, verify=dev.verify_tls) as http:
		r = await http.get(dev.smart_url)
		r.raise_for_status()
	return parse_smart(r.text)


async def read_proxmox(cfg, secret: str) -> dict[str, Any]:
	"""Node stats plus guest list from the Proxmox API (token needs PVEAuditor)."""
	headers = {"Authorization": f"PVEAPIToken={cfg.proxmox_token_id}={secret}"}
	async with httpx.AsyncClient(
		base_url=cfg.url.rstrip("/"), headers=headers, verify=cfg.verify_tls, timeout=10
	) as http:
		r = await http.get("/api2/json/nodes")
		r.raise_for_status()
		nodes = r.json()["data"]
		node = (
			next((n for n in nodes if n["node"] == cfg.proxmox_node), None)
			if cfg.proxmox_node
			else None
		)
		node = node or (nodes[0] if nodes else None)
		if not node:
			raise RuntimeError("Proxmox returned no nodes")
		name = node["node"]
		storages = (await http.get(f"/api2/json/nodes/{name}/storage")).json().get("data", [])
		guests = []
		for kind in ("lxc", "qemu"):
			resp = await http.get(f"/api2/json/nodes/{name}/{kind}")
			if resp.status_code == 200:
				for g in resp.json().get("data", []):
					guests.append(
						{
							"id": g.get("vmid"),
							"name": g.get("name"),
							"kind": kind,
							"status": g.get("status"),
							"cpu": round((g.get("cpu") or 0) * 100, 1),
							"mem_pct": pct(g.get("mem"), g.get("maxmem")),
							# LXC root-disk usage. VMs report 0 here unless the QEMU guest
							# agent is installed, so the HUD only shows disk for LXCs.
							"disk_pct": pct(g.get("disk"), g.get("maxdisk"))
							if kind == "lxc"
							else None,
							"mem_mb": round((g.get("mem") or 0) / 2**20),
							"uptime_s": g.get("uptime"),
						}
					)
		rrd = await http.get(f"/api2/json/nodes/{name}/rrddata", params={"timeframe": "hour"})
		points = [
			p
			for p in (rrd.json().get("data", []) if rrd.status_code == 200 else [])
			if p.get("netin") is not None
		]
	real = [s for s in storages if s.get("total") and s.get("active", 1) and s.get("enabled", 1)]
	fullest = max(real, key=lambda s: s.get("used", 0) / s["total"], default=None)
	# rrddata gives bytes/second averaged per minute; the last point is the freshest.
	# Convert to bits/second so it compares directly with the link speed.
	net = net_in_bps = net_out_bps = None
	link_bps = max(1, cfg.link_mbps) * 1_000_000
	if points:
		last = points[-1]
		net_in_bps = int((last.get("netin") or 0) * 8)
		net_out_bps = int((last.get("netout") or 0) * 8)
		net = pct(net_in_bps + net_out_bps, link_bps)
	return {
		"node": name,
		"cpu": pct(node.get("cpu"), 1),
		"memory": pct(node.get("mem"), node.get("maxmem")),
		"storage": pct(fullest.get("used"), fullest["total"])
		if fullest
		else pct(node.get("disk"), node.get("maxdisk")),
		"network": net,
		"storage_detail": {
			"mount": fullest.get("storage"),
			"used_gb": round(fullest.get("used", 0) / 1e9),
			"size_gb": round(fullest["total"] / 1e9),
		}
		if fullest
		else None,
		"uptime_s": node.get("uptime"),
		"guests": sorted(guests, key=lambda g: g["id"] or 0),
		# Directional traffic for the orb's outer ring (inbound one way, outbound the other).
		"net_in_bps": net_in_bps,
		"net_out_bps": net_out_bps,
		"net_in_pct": pct(net_in_bps, link_bps) if net_in_bps is not None else None,
		"net_out_pct": pct(net_out_bps, link_bps) if net_out_bps is not None else None,
		# Every active storage pool, fullest first, for the Proxmox sidebar screen.
		"storages": sorted(
			(
				{
					"name": st.get("storage"),
					"type": st.get("type"),
					"shared": bool(st.get("shared")),
					"used_pct": pct(st.get("used"), st["total"]),
					"used_gb": round(st.get("used", 0) / 1e9),
					"size_gb": round(st["total"] / 1e9),
				}
				for st in real
			),
			key=lambda st: -(st["used_pct"] or 0),
		),
	}


class DevicesCollector(Collector):
	name = "devices"
	runs_in_demo = True

	def __init__(self, app):
		super().__init__(app)
		self.readers = {"left": NodeExporterReader(), "right": NodeExporterReader()}

	@property
	def interval(self) -> int:
		return self.app.config.devices.interval_seconds

	@property
	def enabled(self) -> bool:
		d = self.app.config.devices
		return d.enabled and (d.left.kind != "off" or d.right.kind != "off")

	async def read_side(self, side: str) -> dict[str, Any]:
		dev = getattr(self.app.config.devices, side)
		base = {
			"label": dev.label,
			"top": dev.top_metric,
			"bottom": dev.bottom_metric,
			"kind": dev.kind,
			"link_mbps": dev.link_mbps,  # the HUD's network ring scales against this
		}
		if dev.kind == "off":
			return {**base, "ok": False, "error": "off"}
		try:
			if dev.kind == "proxmox":
				secret = self.app.secret("proxmox_token_secret")
				if not (dev.proxmox_token_id and secret):
					raise RuntimeError("Proxmox token not set")
				values = await read_proxmox(dev, secret)
			else:
				async with httpx.AsyncClient(timeout=10, verify=dev.verify_tls) as http:
					r = await http.get(dev.url)
					r.raise_for_status()
				values = self.readers[side].read(r.text, dev.storage_path, dev.link_mbps)
			return {**base, "ok": True, "error": None, **values}
		except Exception as exc:  # noqa: BLE001 - one side failing must not blank the other
			return {**base, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}

	async def collect(self) -> dict:
		# Each side carries its own ok/error, so the HUD can say which one is offline.
		return {"left": await self.read_side("left"), "right": await self.read_side("right")}
