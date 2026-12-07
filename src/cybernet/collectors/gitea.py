"""Gitea: open Renovate PRs, their CI state and what they bump."""

from typing import Any

from .. import semver
from ..core import App
from .base import Collector, http_client


class GiteaClient:
	def __init__(self, url: str, token: str | None):
		headers = {"Authorization": f"token {token}"} if token else {}
		self.http = http_client(url, headers=headers, timeout_seconds=15)

	async def close(self) -> None:
		await self.http.aclose()

	async def get(self, path: str, **params: Any) -> Any:
		r = await self.http.get(f"/api/v1{path}", params=params or None)
		r.raise_for_status()
		return r.json()

	async def open_pulls(self, repo: str) -> list[dict]:
		return await self.get(f"/repos/{repo}/pulls", state="open", limit=50)

	async def pull(self, repo: str, number: int) -> dict:
		return await self.get(f"/repos/{repo}/pulls/{number}")

	async def diff(self, repo: str, number: int) -> str:
		r = await self.http.get(f"/api/v1/repos/{repo}/pulls/{number}.diff")
		r.raise_for_status()
		return r.text

	async def status(self, repo: str, sha: str) -> dict:
		return await self.get(f"/repos/{repo}/commits/{sha}/status")

	async def merge(self, repo: str, number: int, head_sha: str, style: str = "merge") -> None:
		# head_commit_id makes Gitea refuse the merge if the branch moved after we checked it.
		r = await self.http.post(
			f"/api/v1/repos/{repo}/pulls/{number}/merge",
			json={
				"Do": style,
				"head_commit_id": head_sha,
				"delete_branch_after_merge": False,
			},
		)
		if r.status_code >= 400:
			raise RuntimeError(f"merge refused ({r.status_code}): {r.text[:200]}")


def is_renovate(author: str | None, head_ref: str | None, cfg) -> bool:
	"""Author and branch prefix must both match."""
	return author == cfg.renovate_author and (head_ref or "").startswith(cfg.renovate_branch_prefix)


def ci_state(status: dict, required: list[str]) -> str:
	"""success | pending | failure | none, honoring required contexts when listed."""
	statuses = status.get("statuses") or []
	if not statuses:
		return "none"
	if required:
		by_ctx = {s.get("context"): (s.get("status") or s.get("state")) for s in statuses}
		states = [by_ctx.get(ctx) for ctx in required]
		if any(s in ("failure", "error") for s in states):
			return "failure"
		if all(s == "success" for s in states):
			return "success"
		return "pending"
	state = status.get("state") or ""
	if state in ("failure", "error"):
		return "failure"
	return "success" if state == "success" else "pending"


class GiteaCollector(Collector):
	name = "gitea"

	def __init__(self, app: App):
		super().__init__(app)
		self._diff_cache: dict[str, dict] = {}
		self._announced: set[str] = set()

	@property
	def interval(self) -> int:
		return self.app.config.gitea.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.gitea.enabled

	async def collect(self) -> dict:
		cfg = self.app.config.gitea
		zero_major = self.app.config.gateway.treat_zero_minor_as_major
		client = GiteaClient(cfg.url, self.app.secret("gitea_read_token"))
		prs = []
		try:
			for repo in cfg.repos:
				for p in await client.open_pulls(repo):
					author = (p.get("user") or {}).get("login")
					sha = (p.get("head") or {}).get("sha")
					item = {
						"repo": repo,
						"number": p["number"],
						"title": p.get("title", ""),
						"author": author,
						"renovate": is_renovate(author, (p.get("head") or {}).get("ref"), cfg),
						"head_sha": sha,
						"head_ref": (p.get("head") or {}).get("ref"),
						"url": p.get("html_url"),
						"mergeable": p.get("mergeable"),
						"created": p.get("created_at"),
					}
					if item["renovate"] and sha:
						key = f"{repo}#{p['number']}@{sha}"
						if key not in self._diff_cache:
							diff = await client.diff(repo, p["number"])
							changes = semver.analyze_diff(diff, zero_major)
							self._diff_cache[key] = {
								"bump": semver.overall(changes),
								"paths": semver.changed_paths(diff),
								"changes": [
									{
										"old": c.old,
										"new": c.new,
										"bump": c.bump,
										"line": c.line_after.strip()[:160],
									}
									for c in changes[:20]
								],
							}
						item.update(self._diff_cache[key])
						item["ci"] = ci_state(await client.status(repo, sha), cfg.required_checks)
					prs.append(item)
		finally:
			await client.close()
		live = {f"{p['repo']}#{p['number']}@{p['head_sha']}" for p in prs}
		self._diff_cache = {k: v for k, v in self._diff_cache.items() if k in live}
		renovate = [p for p in prs if p["renovate"]]
		return {
			"prs": prs,
			"renovate": {
				"pending": len(renovate),
				"ready": sum(1 for p in renovate if p.get("ci") == "success"),
				"majors": sum(1 for p in renovate if p.get("bump") in ("major", "unknown")),
			},
		}

	async def after(self, data: dict) -> None:
		await self.close_stale_requests(data)
		allow_no_ci = self.app.config.gitea.allow_merge_without_ci
		for p in data["prs"]:
			if not p["renovate"]:
				continue
			ready = p.get("ci") == "success" or (allow_no_ci and p.get("ci") == "none")
			key = f"{p['repo']}#{p['number']}@{p['head_sha']}"
			if ready and key not in self._announced:
				# Remember across restarts, or every restart re-triggers a review of the same PR.
				seen = self.app.store.get("pr_announced", [])
				self._announced.add(key)
				if key in seen:
					continue
				self.app.store.put("pr_announced", (seen + [key])[-300:])
				self.app.bus.publish(
					"pr_ready", repo=p["repo"], number=p["number"], bump=p.get("bump")
				)

	async def close_stale_requests(self, data: dict) -> None:
		"""A request about a PR that was merged or closed in Gitea (by hand, or by Renovate)
		is no longer a decision: resolve it, saying what happened."""
		if self.app.demo:
			return
		open_prs = {f"{p['repo']}#{p['number']}" for p in data["prs"]}
		stale = []
		for r in self.app.store.requests():
			act = r.get("action") or {}
			params = act.get("params") or {}
			if (
				act.get("action") == "merge_renovate_pr"
				and params.get("repo") in self.app.config.gitea.repos
			):
				ref = f"{params['repo']}#{params['number']}"
				if ref not in open_prs:
					stale.append((r["id"], params["repo"], int(params["number"])))
		if not stale:
			return
		client = GiteaClient(self.app.config.gitea.url, self.app.secret("gitea_read_token"))
		try:
			for rid, repo, number in stale:
				try:
					pr = await client.pull(repo, number)
				except Exception:  # noqa: BLE001 - try again next poll
					continue
				if pr.get("state") == "open":
					continue
				who = (pr.get("merged_by") or {}).get("login")
				how = (
					f"merged in Gitea{f' by {who}' if who else ''}"
					if pr.get("merged")
					else "closed in Gitea without merging"
				)
				self.app.store.resolve_request(
					rid, "resolved", "gitea", f"{repo}#{number} was {how}"
				)
				self.app.store.audit(
					actor="gitea",
					action="request_resolved",
					target=f"request:{rid}",
					decision="executed",
					result=f"{repo}#{number} {how}",
				)
				self.app.bus.publish("request", id=rid)
		finally:
			await client.close()
