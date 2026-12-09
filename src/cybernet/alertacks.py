"""Acknowledged alerts: The owner has seen it, so stop nagging until it clears.

An alert row (console Alerts card) shows something wrong right now, and it clears by
itself on the first poll where the problem is gone. Some stay for days: an indexer
that is down at the provider, a pool the owner already knows is filling. Acknowledging one
takes it off the Alerts card, the Action Needed badge, the orb and the heartbeat's
failure list, and closes its open notice. It stays listed under Acknowledged.

An ack lasts only while the issue does. When the issue clears, the ack is dropped, so
if it comes back later it alerts again. Infra issues that become news again while open
(a new failed backup run, a warning turning into an alert) drop their ack too.

Alert ids are "<source>:<issue key>", source "media" or "infra". A media alert id is
also the dedupe of the watchdog's notice for it.
"""

import time
from collections.abc import Iterable
from typing import Any

ACK_KEY = "alert_acks"


def alert_id(source: str, key: str) -> str:
	return f"{source}:{key}"


def acks(app: Any) -> dict[str, dict]:
	return app.store.get(ACK_KEY, {}) or {}


def is_acked(app: Any, source: str, key: str) -> bool:
	return alert_id(source, key) in acks(app)


def acknowledge(app: Any, aid: str, message: str, by: str = "tom") -> None:
	"""Quiet one alert until it clears, and close its open notice if it has one."""
	saved = acks(app)
	saved[aid] = {"ts": time.time(), "by": by, "message": message[:300]}
	app.store.put(ACK_KEY, saved)
	for rid in app.store.pending_request_ids(aid):
		app.store.resolve_request(rid, "resolved", by, "alert acknowledged")
		app.bus.publish("request", id=rid)
	app.store.audit(
		actor=by, action="alert_acknowledged", target=aid, decision="executed", result=message[:300]
	)


def unacknowledge(app: Any, aid: str, by: str = "tom") -> bool:
	saved = acks(app)
	if saved.pop(aid, None) is None:
		return False
	app.store.put(ACK_KEY, saved)
	app.store.audit(actor=by, action="alert_unacknowledged", target=aid, decision="executed")
	return True


def drop(app: Any, source: str, keys: Iterable[str]) -> None:
	"""Forget acks for issues that cleared (or are news again), so a repeat alerts."""
	saved = acks(app)
	gone = [a for a in (alert_id(source, k) for k in keys) if a in saved]
	if gone:
		for a in gone:
			del saved[a]
		app.store.put(ACK_KEY, saved)
