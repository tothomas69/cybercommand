"""SQLite store: one file, shared by collectors, gateway, agents and the HUD.

Calls are synchronous. Every query here is a local, indexed, sub-millisecond
operation, so running them on the event loop is simpler than a thread pool
and fast enough for one household.
"""

import contextlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS secrets (
    name TEXT PRIMARY KEY,
    ciphertext BLOB NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    ok INTEGER NOT NULL,
    ts REAL NOT NULL,
    last_ok REAL,
    error TEXT,
    data TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    trigger TEXT,
    reason TEXT,
    decision TEXT NOT NULL,
    result TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE INDEX IF NOT EXISTS audit_action ON audit(action, decision, ts);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT,
    action TEXT,
    dedupe TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_ts REAL,
    resolved_by TEXT,
    result TEXT
);
CREATE INDEX IF NOT EXISTS requests_status ON requests(status);
CREATE TABLE IF NOT EXISTS spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    day TEXT NOT NULL,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read INTEGER NOT NULL,
    cache_write INTEGER NOT NULL,
    usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS spend_day ON spend(day);
CREATE TABLE IF NOT EXISTS bees (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    task TEXT,
    pct INTEGER,
    updated REAL NOT NULL,
    raw TEXT
);
"""


def now() -> float:
	return time.time()


def iso(ts: float | None) -> str | None:
	if ts is None:
		return None
	return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
	def __init__(self, path: Path | str):
		self.path = str(path)
		self._lock = threading.RLock()
		if self.path != ":memory:":
			# Holds the session secret and the console password hash: owner-only.
			fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
			os.close(fd)
			with contextlib.suppress(OSError):
				os.chmod(self.path, 0o600)
		self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
		self._db.row_factory = sqlite3.Row
		self._db.execute("PRAGMA journal_mode=WAL")
		self._db.execute("PRAGMA busy_timeout=5000")
		self._db.executescript(SCHEMA)

	def close(self) -> None:
		# Fold the WAL back into the main file, so a stopped Cybernet leaves one complete
		# cybernet.db. Never open the database from the host while the container runs:
		# Docker Desktop's file sharing does not keep the -shm index in step between the
		# host and the VM, so a host-side write can throw away the container's newest changes.
		with self._lock:
			try:
				self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
			finally:
				self._db.close()

	@contextlib.contextmanager
	def transaction(self) -> Iterator[None]:
		"""All writes inside commit together or not at all (e.g. a secret and its audit row)."""
		with self._lock:
			self._db.execute("BEGIN IMMEDIATE")
			try:
				yield
			except BaseException:
				self._db.execute("ROLLBACK")
				raise
			self._db.execute("COMMIT")

	def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
		with self._lock:
			return self._db.execute(sql, params)

	def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
		with self._lock:
			return [dict(r) for r in self._db.execute(sql, params).fetchall()]

	def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
		rows = self.query(sql, params)
		return rows[0] if rows else None

	# ---- key/value ----

	def get(self, key: str, default: Any = None) -> Any:
		row = self.one("SELECT value FROM kv WHERE key = ?", (key,))
		return json.loads(row["value"]) if row else default

	def put(self, key: str, value: Any) -> None:
		self.execute(
			"INSERT INTO kv(key, value, updated) VALUES(?, ?, ?) "
			"ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
			(key, json.dumps(value), now()),
		)

	# ---- sources ----

	def source_ok(self, name: str, data: Any) -> None:
		t = now()
		self.execute(
			"INSERT INTO sources(name, ok, ts, last_ok, error, data) VALUES(?, 1, ?, ?, NULL, ?) "
			"ON CONFLICT(name) DO UPDATE SET ok = 1, ts = excluded.ts, last_ok = excluded.last_ok, "
			"error = NULL, data = excluded.data",
			(name, t, t, json.dumps(data)),
		)

	def source_error(self, name: str, error: str) -> None:
		# Keep the last good data so the HUD can show it as stale rather than blank.
		self.execute(
			"INSERT INTO sources(name, ok, ts, error) VALUES(?, 0, ?, ?) "
			"ON CONFLICT(name) DO UPDATE SET ok = 0, ts = excluded.ts, error = excluded.error",
			(name, now(), error[:500]),
		)

	def source(self, name: str) -> dict[str, Any] | None:
		row = self.one("SELECT * FROM sources WHERE name = ?", (name,))
		if row and row["data"]:
			row["data"] = json.loads(row["data"])
		return row

	def sources(self) -> dict[str, dict[str, Any]]:
		out = {}
		for row in self.query("SELECT * FROM sources"):
			row["data"] = json.loads(row["data"]) if row["data"] else None
			out[row["name"]] = row
		return out

	# ---- audit ----

	def audit(
		self,
		*,
		actor: str,
		action: str,
		decision: str,
		target: str | None = None,
		trigger: str | None = None,
		reason: str | None = None,
		result: str | None = None,
		detail: Any = None,
	) -> int:
		cur = self.execute(
			"INSERT INTO audit(ts, actor, action, target, trigger, reason, decision, result, detail) "
			"VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
			(
				now(),
				actor,
				action,
				target,
				trigger,
				reason,
				decision,
				result,
				json.dumps(detail) if detail is not None else None,
			),
		)
		return int(cur.lastrowid)

	def audit_rows(
		self, limit: int = 100, action: str | None = None, since: float | None = None
	) -> list[dict]:
		sql, params = "SELECT * FROM audit WHERE 1=1", []
		if action:
			sql += " AND action = ?"
			params.append(action)
		if since:
			sql += " AND ts >= ?"
			params.append(since)
		sql += " ORDER BY id DESC LIMIT ?"
		params.append(limit)
		rows = self.query(sql, tuple(params))
		for r in rows:
			r["detail"] = json.loads(r["detail"]) if r["detail"] else None
		return rows

	def count_executed(self, action: str, since: float, target: str | None = None) -> int:
		sql = (
			"SELECT COUNT(*) AS n FROM audit WHERE action = ? AND decision = 'executed' AND ts >= ?"
		)
		params: list[Any] = [action, since]
		if target is not None:
			sql += " AND target = ?"
			params.append(target)
		return int(self.one(sql, tuple(params))["n"])

	# ---- requests for the owner ----

	def add_request(
		self,
		kind: str,
		title: str,
		detail: Any = None,
		action: Any = None,
		dedupe: str | None = None,
	) -> int | None:
		"""Open a request unless an identical pending one exists. Returns the id, or None if deduped."""
		if dedupe and self.one(
			"SELECT id FROM requests WHERE dedupe = ? AND status = 'pending'", (dedupe,)
		):
			return None
		cur = self.execute(
			"INSERT INTO requests(ts, kind, title, detail, action, dedupe) VALUES(?, ?, ?, ?, ?, ?)",
			(
				now(),
				kind,
				title,
				json.dumps(detail) if detail is not None else None,
				json.dumps(action) if action is not None else None,
				dedupe,
			),
		)
		return int(cur.lastrowid)

	def requests(self, status: str | None = "pending", limit: int = 100) -> list[dict]:
		if status:
			rows = self.query(
				"SELECT * FROM requests WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
			)
		else:
			rows = self.query("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,))
		for r in rows:
			r["detail"] = json.loads(r["detail"]) if r["detail"] else None
			r["action"] = json.loads(r["action"]) if r["action"] else None
		return rows

	def pending_request_ids(self, dedupe: str) -> list[int]:
		rows = self.query(
			"SELECT id FROM requests WHERE dedupe = ? AND status = 'pending'", (dedupe,)
		)
		return [int(r["id"]) for r in rows]

	def update_request_detail(self, rid: int, detail: Any) -> None:
		self.execute("UPDATE requests SET detail = ? WHERE id = ?", (json.dumps(detail), rid))

	def resolve_request(self, rid: int, status: str, by: str, result: str | None = None) -> None:
		self.execute(
			"UPDATE requests SET status = ?, resolved_ts = ?, resolved_by = ?, result = ? WHERE id = ?",
			(status, now(), by, result, rid),
		)

	# ---- spend ----

	def add_spend(
		self,
		*,
		day: str,
		agent: str,
		model: str,
		input_tokens: int,
		output_tokens: int,
		cache_read: int,
		cache_write: int,
		usd: float,
	) -> None:
		self.execute(
			"INSERT INTO spend(ts, day, agent, model, input_tokens, output_tokens, cache_read, cache_write, usd) "
			"VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
			(now(), day, agent, model, input_tokens, output_tokens, cache_read, cache_write, usd),
		)

	def spend_for_day(self, day: str) -> float:
		return float(
			self.one("SELECT COALESCE(SUM(usd), 0) AS s FROM spend WHERE day = ?", (day,))["s"]
		)

	def spend_breakdown(self, day: str) -> list[dict]:
		return self.query(
			"SELECT agent, model, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens, "
			"SUM(output_tokens) AS output_tokens, SUM(cache_read) AS cache_read, SUM(usd) AS usd "
			"FROM spend WHERE day = ? GROUP BY agent, model ORDER BY usd DESC",
			(day,),
		)

	def spend_between(self, first: str, last: str) -> float:
		"""Total USD for days first..last inclusive (YYYY-MM-DD strings sort as dates)."""
		return float(
			self.one(
				"SELECT COALESCE(SUM(usd), 0) AS s FROM spend WHERE day >= ? AND day <= ?",
				(first, last),
			)["s"]
		)

	def spend_days(self, first: str, last: str) -> list[dict]:
		"""Per-day totals for days first..last inclusive, oldest first."""
		return self.query(
			"SELECT day, COUNT(*) AS calls, SUM(usd) AS usd FROM spend "
			"WHERE day >= ? AND day <= ? GROUP BY day ORDER BY day",
			(first, last),
		)

	def spend_calls(self, day: str, limit: int = 5) -> list[dict]:
		"""The most expensive single calls of a day, priciest first, to explain a spike."""
		return self.query(
			"SELECT ts, agent, model, input_tokens, output_tokens, cache_read, cache_write, usd "
			"FROM spend WHERE day = ? ORDER BY usd DESC LIMIT ?",
			(day, limit),
		)

	def spend_rows(self, day: str) -> list[dict]:
		"""Every call of a day in time order (ts + usd), for the hourly picture."""
		return self.query("SELECT ts, usd FROM spend WHERE day = ? ORDER BY ts", (day,))

	# ---- bees ----

	def upsert_bee(
		self, bee_id: str, state: str, task: str | None, pct: int | None, raw: Any
	) -> None:
		self.execute(
			"INSERT INTO bees(id, state, task, pct, updated, raw) VALUES(?, ?, ?, ?, ?, ?) "
			"ON CONFLICT(id) DO UPDATE SET state = excluded.state, task = excluded.task, pct = excluded.pct, "
			"updated = excluded.updated, raw = excluded.raw",
			(bee_id, state, task, pct, now(), json.dumps(raw)),
		)

	def bees(self) -> list[dict]:
		return self.query("SELECT id, state, task, pct, updated FROM bees ORDER BY id")

	def prune_bees(self, older_than: float) -> int:
		return self.execute("DELETE FROM bees WHERE updated < ?", (older_than,)).rowcount
