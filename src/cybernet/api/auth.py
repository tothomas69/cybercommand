"""Admin login (password + signed cookie), service bearer tokens, HUD key."""

import asyncio
import hashlib
import hmac
import logging
import secrets
import threading
import time

from fastapi import HTTPException, Request, WebSocket
from itsdangerous import BadSignature, URLSafeTimedSerializer

from ..config import CONSOLE_PASSWORD, CONSOLE_PASSWORD_KV
from ..core import App

COOKIE = "cybernet_session"
SESSION_DAYS = 30
PW_KEY = CONSOLE_PASSWORD_KV
MIN_PASSWORD_LENGTH = 9

log = logging.getLogger(__name__)

# scrypt cost (OWASP minimum: N=2^17, r=8, p=1, about 128 MiB per hash). Records saved
# with an older cost keep their own N and are re-hashed at the next successful login.
SCRYPT_N = 2**17
LEGACY_SCRYPT_N = 2**14
_SCRYPT_MAXMEM = 256 * 1024 * 1024
# One hash at a time, so a burst of login attempts can't exhaust memory.
_hash_lock = threading.Lock()

# Failed logins: after MAX_FAILURES from one address inside FAILURE_WINDOW seconds,
# that address is locked out until the window has passed.
MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60
_failures: dict[str, list[float]] = {}

# One-time code that authorizes first-run setup; printed to the log at startup.
_setup_code: str | None = None


def _hash(password: str, salt: bytes, n: int) -> str:
	return hashlib.scrypt(password.encode(), salt=salt, n=n, r=8, p=1, maxmem=_SCRYPT_MAXMEM).hex()


def _record(password: str) -> dict:
	salt = secrets.token_bytes(16)
	return {"salt": salt.hex(), "hash": _hash(password, salt, SCRYPT_N), "n": SCRYPT_N}


def has_password(app: App) -> bool:
	return bool(app.store.get(PW_KEY))


def set_password(
	app: App, password: str, *, actor: str, via: str | None = None, how: str = "changed"
) -> None:
	"""Set the console password; audited and ledgered like a secret (who, from where)."""
	if len(password) < MIN_PASSWORD_LENGTH:
		raise HTTPException(400, f"Use at least {MIN_PASSWORD_LENGTH} characters.")
	rec = _record(password)
	with app.vault.ledger.lock, app.store.transaction():
		app.store.put(PW_KEY, rec)
		# Rotating the session secret signs everyone out.
		app.store.put("session_secret", secrets.token_hex(32))
		app.store.audit(
			actor=actor,
			action="console_password_change",
			target=CONSOLE_PASSWORD,
			decision="executed",
			reason=how,
			detail={"via": via} if via else None,
		)
		app.vault.record_console_password(rec, actor=actor, via=via)


def check_password(app: App, password: str) -> bool:
	rec = app.store.get(PW_KEY)
	if not rec:
		return False
	n = rec.get("n", LEGACY_SCRYPT_N)
	ok = hmac.compare_digest(_hash(password, bytes.fromhex(rec["salt"]), n), rec["hash"])
	if ok and n != SCRYPT_N:
		app.store.put(PW_KEY, _record(password))
	return ok


def _check_serialized(app: App, password: str) -> bool:
	with _hash_lock:
		return check_password(app, password)


async def check_password_async(app: App, password: str) -> bool:
	"""check_password off the event loop, one at a time."""
	return await asyncio.to_thread(_check_serialized, app, password)


def login_locked(ip: str) -> bool:
	cutoff = time.monotonic() - FAILURE_WINDOW
	recent = [t for t in _failures.get(ip, []) if t > cutoff]
	if recent:
		_failures[ip] = recent
	else:
		_failures.pop(ip, None)
	return len(recent) >= MAX_FAILURES


def record_failure(ip: str) -> None:
	_failures.setdefault(ip, []).append(time.monotonic())
	if len(_failures) > 10_000:  # bound memory under a spray from many addresses
		_failures.clear()


def clear_failures(ip: str) -> None:
	_failures.pop(ip, None)


def ensure_setup_code(app: App) -> str | None:
	"""Create and log a one-time setup code while no console password exists."""
	global _setup_code
	if has_password(app):
		_setup_code = None
		return None
	if _setup_code is None:
		_setup_code = secrets.token_urlsafe(9)
		log.warning("No console password is set. First-run setup code: %s", _setup_code)
	return _setup_code


def setup_code_ok(code: str | None) -> bool:
	return bool(code and _setup_code and hmac.compare_digest(code.encode(), _setup_code.encode()))


def clear_setup_code() -> None:
	global _setup_code
	_setup_code = None


def end_sessions(app: App) -> None:
	"""Sign every browser out by rotating the cookie signing secret."""
	app.store.put("session_secret", secrets.token_hex(32))


def _serializer(app: App) -> URLSafeTimedSerializer:
	secret = app.store.get("session_secret")
	if not secret:
		secret = secrets.token_hex(32)
		app.store.put("session_secret", secret)
	return URLSafeTimedSerializer(secret, salt="cybernet-admin")


def make_session(app: App) -> str:
	return _serializer(app).dumps({"u": "admin"})


def is_admin(app: App, request: Request) -> bool:
	token = request.cookies.get(COOKIE)
	if not token:
		return False
	try:
		_serializer(app).loads(token, max_age=SESSION_DAYS * 86400)
		return True
	except BadSignature:
		return False


async def failed_login_delay() -> None:
	await asyncio.sleep(1.5)


def bearer(request: Request) -> str | None:
	h = request.headers.get("authorization", "")
	return h[7:].strip() if h.lower().startswith("bearer ") else None


def service_ok(app: App, request: Request, secret_name: str) -> bool:
	tok = bearer(request)
	expected = app.secret(secret_name)
	return bool(tok and expected and hmac.compare_digest(tok.encode(), expected.encode()))


def hud_ok(app: App, key: str | None) -> bool:
	if not app.config.hud.require_key:
		return True
	expected = app.secret("hud_key")
	return bool(key and expected and hmac.compare_digest(key.encode(), expected.encode()))


def hud_ok_ws(app: App, ws: WebSocket) -> bool:
	return hud_ok(app, ws.query_params.get("key"))
