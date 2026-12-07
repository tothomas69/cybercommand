"""An Obsidian vault, worked on through its own git clone.

Obsidian's REST-API plugins only answer while the desktop app is open, so the
orchestrator keeps its own clone instead. It only ever adds new files in the
inbox folder; other devices pull them like any other edit.
"""

import asyncio
import base64
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .. import spend
from ..agents.safety import redact
from ..core import App

log = logging.getLogger(__name__)

MAX_READ_CHARS = 20000
MAX_SEARCH_HITS = 20


class GitError(RuntimeError):
	pass


def safe_filename(title: str) -> str:
	name = re.sub(r"[\\/:*?\"<>|#^\[\]]+", " ", title).strip()
	return re.sub(r"\s+", " ", name)[:90] or "note"


def same_repo(a: str, b: str) -> bool:
	"""Same repository, ignoring credentials in the URL, letter case of the host, and .git."""

	def key(url: str) -> tuple[str, str]:
		u = urlsplit(url.strip())
		path = u.path.rstrip("/").removesuffix(".git").lower()
		return ((u.hostname or "").lower() + (f":{u.port}" if u.port else ""), path)

	return key(a) == key(b)


def without_credentials(url: str) -> str:
	"""The URL with any user:password@ removed, for messages and logs."""
	u = urlsplit(url.strip())
	if not (u.username or u.password):
		return url
	host = (u.hostname or "") + (f":{u.port}" if u.port else "")
	return u._replace(netloc=host).geturl()


class Vault:
	def __init__(self, app: App):
		self.app = app
		self.dir = app.settings.data_dir / "vault"
		self._lock = asyncio.Lock()

	async def _git(self, *args: str, cwd: Path | None = None) -> str:
		cfg = self.app.config.obsidian
		token = self.app.secret("obsidian_token")
		env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
		if token:
			# Passed per command through the environment: never written into .git/config,
			# and not on the command line, where other local processes could read it.
			basic = base64.b64encode(f"{cfg.git_username}:{token}".encode()).decode()
			env |= {
				"GIT_CONFIG_COUNT": "1",
				"GIT_CONFIG_KEY_0": "http.extraHeader",
				"GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
			}
		proc = await asyncio.create_subprocess_exec(
			"git",
			*args,
			cwd=str(cwd or self.dir),
			env=env,
			stdout=asyncio.subprocess.PIPE,
			stderr=asyncio.subprocess.PIPE,
		)
		try:
			out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
		except TimeoutError:
			proc.kill()
			await proc.wait()
			raise GitError(f"git {args[0]} timed out") from None
		if proc.returncode != 0:
			msg = redact(err.decode(errors="replace").strip())[:300]
			raise GitError(f"git {args[0]} failed: {msg}")
		return out.decode(errors="replace")

	async def ensure(self) -> None:
		cfg = self.app.config.obsidian
		if not cfg.repo_url:
			raise GitError("Vault repo URL is not set (Integrations > Obsidian vault)")
		if not (self.dir / ".git").exists():
			self.dir.parent.mkdir(parents=True, exist_ok=True)
			await self._git(
				"clone",
				"--branch",
				cfg.branch,
				"--",
				cfg.repo_url,
				str(self.dir),
				cwd=self.dir.parent,
			)
			await self._git("config", "user.name", cfg.author_name)
			await self._git("config", "user.email", cfg.author_email)
		else:
			# The clone stays after the URL changes. Pulling from it would "pass" with a
			# Vault repo URL that is wrong, so the two must match.
			origin = (await self._git("remote", "get-url", "origin")).strip()
			if same_repo(origin, cfg.repo_url):
				await self._git("pull", "--rebase", "--quiet", "origin", cfg.branch)
			else:
				raise GitError(
					f"The vault clone in {self.dir} comes from {without_credentials(origin)}, but "
					f"Vault repo URL is {without_credentials(cfg.repo_url)}. Correct Vault repo URL. If the vault really moved, delete "
					f"{self.dir} so that the next test clones the new repository."
				)

	async def write_note(self, title: str, body: str, kind: str, actor: str) -> str:
		cfg = self.app.config.obsidian
		async with self._lock:
			await self.ensure()
			now = datetime.now(spend.tz(self.app))
			inbox = self.dir / cfg.inbox_folder
			inbox.mkdir(parents=True, exist_ok=True)
			stem = f"{now:%Y-%m-%d %H%M} {safe_filename(title)}"
			path = inbox / f"{stem}.md"
			n = 2
			while path.exists():  # never overwrite: inbox notes are append-only
				path = inbox / f"{stem} ({n}).md"
				n += 1
			front = (
				f"---\ncreated: {now.isoformat(timespec='minutes')}\nsource: cybernet\nagent: {actor}\n"
				f"kind: {kind}\ntags: [cybernet, {kind}]\n---\n\n"
			)
			path.write_text(front + f"# {title}\n\n" + body.strip() + "\n", encoding="utf-8")
			rel = str(path.relative_to(self.dir))
			await self._git("add", "--", rel)
			await self._git("commit", "-q", "-m", f"cybernet: {kind} note '{title[:60]}'")
			try:
				await self._git("push", "-q", "origin", f"HEAD:{cfg.branch}")
			except GitError:
				await self._git("pull", "--rebase", "--quiet", "origin", cfg.branch)
				await self._git("push", "-q", "origin", f"HEAD:{cfg.branch}")
			return rel

	def _resolve(self, rel: str) -> Path:
		p = (self.dir / rel).resolve()
		if not str(p).startswith(str(self.dir.resolve()) + os.sep):
			raise ValueError("path is outside the vault")
		return p

	async def search(self, query: str) -> list[dict]:
		if not (self.dir / ".git").exists():
			await self.ensure()
		q = query.lower().strip()
		if not q:
			return []
		hits: list[dict] = []
		for path in sorted(self.dir.rglob("*.md")):
			if ".git" in path.parts or ".obsidian" in path.parts or ".trash" in path.parts:
				continue
			rel = str(path.relative_to(self.dir))
			try:
				text = path.read_text(encoding="utf-8", errors="replace")
			except OSError:
				continue
			if q in rel.lower():
				hits.append({"path": rel, "line": ""})
			else:
				for line in text.splitlines():
					if q in line.lower():
						hits.append({"path": rel, "line": line.strip()[:200]})
						break
			if len(hits) >= MAX_SEARCH_HITS:
				break
		return hits

	async def read(self, rel: str) -> str:
		p = self._resolve(rel)
		if p.suffix != ".md" or not p.exists():
			raise FileNotFoundError(rel)
		return p.read_text(encoding="utf-8", errors="replace")[:MAX_READ_CHARS]

	async def status(self) -> dict:
		cloned = (self.dir / ".git").exists()
		info: dict = {"cloned": cloned, "path": str(self.dir)}
		if cloned:
			try:
				info["head"] = (await self._git("log", "-1", "--format=%h %s")).strip()
			except GitError as exc:
				info["error"] = str(exc)
		return info
