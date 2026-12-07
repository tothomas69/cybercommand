"""Secrets ledger: an append-only record, outside SQLite, of every saved secret.

The database alone can't prove what happened to a secret. If the file is rolled
back, restored from a copy, or written by something other than cybercommand, the
secret and its audit row disappear together and leave no trace. So every change
is also appended here, one JSON line each, synced to disk before the save returns.
Values stay exactly as the database keeps them: Fernet ciphertext for secrets,
the scrypt hash for the console password.

`Vault.reconcile` compares the two at startup and every few minutes.
"""

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Entries that say what the database should hold. "alert" entries only record
# that a mismatch was reported, so the same one isn't reported twice.
STATE_OPS = ("set", "clear", "restore", "baseline", "adopt")
# Of those, the ones a known actor made: Restore goes back to the last of these.
ATTRIBUTED_OPS = ("set", "clear", "restore", "baseline")


def fingerprint(value: str | None) -> str:
	return hashlib.sha256((value or "").encode()).hexdigest()[:16]


class Ledger:
	def __init__(self, path: Path):
		self.path = Path(path)
		self.checked_path = self.path.with_name(self.path.name + ".checked")
		# Held across "write the database, then the ledger" and across a reconcile,
		# so the watch never sees one half of a save and calls it unrecorded.
		self.lock = threading.RLock()
		self.entries: list[dict[str, Any]] = self._load()

	def _load(self) -> list[dict[str, Any]]:
		if not self.path.exists():
			return []
		out = []
		for line in self.path.read_text().splitlines():
			if not line.strip():
				continue
			try:
				out.append(json.loads(line))
			except ValueError:
				log.error("secrets ledger %s: skipping a damaged line", self.path)
		return out

	def append(self, **entry: Any) -> dict[str, Any]:
		entry = {"ts": time.time(), **entry}
		line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
		with self.lock:
			fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
			try:
				os.write(fd, line)
				os.fsync(fd)
			finally:
				os.close(fd)
			self.entries.append(entry)
		return entry

	def names(self) -> set[str]:
		return {e["name"] for e in self.entries if e.get("op") in STATE_OPS}

	def _last(self, name: str, ops: tuple[str, ...]) -> dict[str, Any] | None:
		for e in reversed(self.entries):
			if e.get("name") == name and e.get("op") in ops:
				return e
		return None

	def state(self, name: str) -> dict[str, Any] | None:
		"""The entry saying what the database should hold now."""
		return self._last(name, STATE_OPS)

	def last_attributed(self, name: str) -> dict[str, Any] | None:
		"""The last change a known actor made (what Restore goes back to)."""
		return self._last(name, ATTRIBUTED_OPS)

	def alerted(self, name: str, fp: str) -> bool:
		"""Already reported this exact mismatch since the last state change?"""
		for e in reversed(self.entries):
			if e.get("name") != name:
				continue
			if e.get("op") in STATE_OPS:
				return False
			if e.get("op") == "alert" and e.get("fp") == fp:
				return True
		return False

	def last_checked(self) -> float | None:
		try:
			return float(json.loads(self.checked_path.read_text())["ts"])
		except (OSError, ValueError, KeyError, TypeError):
			return None

	def mark_checked(self) -> None:
		tmp = self.checked_path.with_name(self.checked_path.name + ".tmp")
		tmp.write_text(json.dumps({"ts": time.time()}))
		tmp.replace(self.checked_path)
