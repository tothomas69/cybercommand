"""Tell the owner about homelab health alerts: one incident email per new alert.

Driven by `infra_issue` from the health collector. Only alert-level issues (failed or
stuck backups, degraded RAID, failing drives, devices or environments not answering, a
pool at `storage_alert_pct`) are emailed, one email per batch; warn-level ones wait
for the morning brief and the daily report. Nothing here opens a notice: the orb
reads the stored issues directly, so it calms down by itself when they clear.

Code, not an agent: it works with the agents off or the Claude budget spent.
"""

import logging

from .collectors.health import INFRA_ISSUES_KEY
from .core import App
from .gateway.gateway import WATCHDOG, Gateway

log = logging.getLogger(__name__)


# How each kind of issue clears, by key prefix, so the email says the right thing.
CLEARS = {
	"backup:": "once a later run of the same backup job succeeds",
	"backup-stuck:": "once the backup finishes or is stopped (then check the guest's lock)",
	"backup-read:": "once the Proxmox API answers again",
	"guest:": "once the guest is running again",
	"guest-lock:": "once the guest is unlocked (pct unlock) or a backup completes",
	"guest-read:": "once the Proxmox API answers again",
	"share:": "once the share's server answers again",
	"share-disabled:": "once the storage is re-enabled",
	"target:": "once Prometheus scrapes the target again",
	"camera:": "once the camera is back online",
	"nvr-hdd:": "once the NVR disk is mounted again",
	"arr-disk:": "once there's free space again",
	"kuma-cert:": "once the certificate is renewed",
	"kuma:": "once Uptime Kuma sees the monitor up again",
	"dhcp-pool:": "once the pool has room again (widen it or shorten leases)",
	"raid:": "once the array has all its drives again (after the rebuild finishes)",
	"disk:": "once the drive is replaced or its error counts stop growing",
	"smart:": "once the SMART exporter answers again",
	"device:": "once the device answers again",
	"env:": "once Portainer can reach the environment again",
	"stopped:": "once the containers are started again",
	"source:": "once the data source reads successfully again",
}


def _clears(key: str) -> str:
	for prefix, text in CLEARS.items():
		if key.startswith(prefix):
			return text
	return "once the storage pool is back under the warning line"  # storage:*


def _section(issue: dict) -> list[str]:
	lines = [f"## {issue['message'][:120]}", issue["message"]]
	if issue.get("errors"):
		lines += ["", "From the task log:", "```", *issue["errors"], "```"]
	lines += ["", f"Clears by itself {_clears(issue['key'])}."]
	return lines


def _body(issues: list[dict]) -> str:
	if len(issues) == 1:
		return "\n".join(_section(issues[0])[1:])  # no heading for a single alert
	out = [f"{len(issues)} homelab alerts at once; they may share one cause.", ""]
	for i in issues:
		out += [*_section(i), ""]
	return "\n".join(out)


def _links(issues: list[dict]) -> list[str]:
	names = ["console"]
	if any(i["source"] == "proxmox" for i in issues):
		names.append("proxmox")
	if any(i["source"] == "portainer" for i in issues):
		names.append("portainer")
	return names


class InfraWatch:
	def __init__(self, app: App, gateway: Gateway):
		self.app, self.gateway = app, gateway

	async def handle(self, issues: list[dict]) -> None:
		"""One email per batch of new alerts: an outage that trips five checks at once is
		one message (and one use of the daily email limit), not five."""
		if self.app.demo:
			return
		alerts = [i for i in issues if i["level"] == "alert"]
		if not alerts:
			return
		for issue in alerts:
			self.app.store.audit(
				actor=WATCHDOG,
				action="infra_watch:alert",
				target=issue["key"],
				decision="executed",
				trigger="infra_issue",
				result=issue["message"][:300],
			)
		title = (
			alerts[0]["message"]
			if len(alerts) == 1
			else f"{len(alerts)} homelab alerts: {alerts[0]['message']}"
		)
		res = await self.gateway.call(
			WATCHDOG,
			"email_report",
			{
				"title": title[:140],
				"body": _body(alerts),
				"kind": "incident",
				"links": _links(alerts),
			},
			reason="homelab health alert",
			trigger="infra_issue",
		)
		if res.status != "executed":
			log.warning("infra watch: alert email %s: %s", res.status, res.message)

	def recovered(self, issues: list[dict]) -> None:
		for issue in issues:
			self.app.store.audit(
				actor=WATCHDOG,
				action="infra_watch:cleared",
				target=issue["key"],
				decision="executed",
				trigger="infra_recovered",
				# Say it's over: a bare message reads as a live problem.
				result=("RESOLVED, no action needed. Was: " + issue["message"])[:300],
			)

	async def loop(self) -> None:
		q = self.app.bus.subscribe()
		try:
			while True:
				ev = await q.get()
				try:
					if ev.kind == "infra_issue":
						await self.handle(ev.data["issues"])
					elif ev.kind == "infra_recovered":
						self.recovered(ev.data["issues"])
				except Exception:  # noqa: BLE001 - never let one alert kill the loop
					log.exception("infra watch failed on %s", ev.kind)
		finally:
			self.app.bus.unsubscribe(q)


__all__ = ["INFRA_ISSUES_KEY", "InfraWatch"]
