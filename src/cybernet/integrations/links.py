"""Named links to the console and the homelab apps, for alert emails.

Emails never carry links from report text (mailfmt escapes it). Callers name the
places instead, and the URLs come from config, so an agent or a log line can't
point the owner anywhere else.
"""

from typing import Literal

LinkName = Literal[
	"console", "sonarr", "radarr", "nzbget", "prowlarr", "jellyfin", "portainer", "proxmox", "kuma"
]
LABELS = {
	"console": "Open the console",
	"sonarr": "Sonarr",
	"radarr": "Radarr",
	"nzbget": "NZBGet",
	"prowlarr": "Prowlarr",
	"jellyfin": "Jellyfin",
	"portainer": "Portainer",
	"proxmox": "Proxmox",
	"kuma": "Uptime Kuma",
}


def url_for(app, name: str) -> str:
	cfg = app.config
	if name == "console":
		base = cfg.general.console_url.rstrip("/")
		return f"{base}/config" if base else ""
	if name == "proxmox":
		dev = next(
			(d for d in (cfg.devices.left, cfg.devices.right) if d.kind == "proxmox" and d.url),
			None,
		)
		return dev.url if dev else ""
	return {
		"sonarr": cfg.media.sonarr_url,
		"radarr": cfg.media.radarr_url,
		"nzbget": cfg.media.nzbget_url,
		"prowlarr": cfg.prowlarr.url,
		"jellyfin": cfg.jellyfin.url,
		"portainer": cfg.portainer.url,
		"kuma": cfg.kuma.url if cfg.kuma.enabled else "",
	}.get(name, "")


def request_links(app, req: dict) -> list[tuple[str, str]]:
	"""(label, url) for the apps a request names in detail["links"], console excluded
	(the request is already in the console). Names only, so a request can't carry a URL."""
	detail = req.get("detail")
	names = detail.get("links") if isinstance(detail, dict) else None
	if not isinstance(names, list):
		# Media notices opened before links were stored: name the apps their text mentions.
		if req.get("kind") != "media" or not isinstance(detail, dict):
			return []
		text = str(detail.get("text") or "").lower()
		names = [n for n in ("sonarr", "radarr", "nzbget", "prowlarr") if n in text]
	return [
		(lbl, u) for lbl, u in resolve(app, [str(n) for n in names]) if lbl != LABELS["console"]
	]


def resolve(app, names: list[str]) -> list[tuple[str, str]]:
	"""(label, url) for each name, console first, duplicates and unset ones dropped."""
	ordered = sorted(dict.fromkeys(names), key=lambda n: n != "console")
	return [(LABELS[n], u) for n in ordered if n in LABELS and (u := url_for(app, n))]
