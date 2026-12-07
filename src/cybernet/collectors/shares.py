"""Probe the network shares Proxmox mounts (NFS, SMB/CIFS), with a hard timeout.

When an NFS export stops answering, Proxmox's storage calls block on the mount: its
API freezes (GUI login is refused), the nightly vzdump hangs and guests stay locked.
Checks that go through that API see nothing. These probes talk to the share's server
directly, so a dead share is caught before (and independently of) Proxmox hanging on it.

- NFS: an RPC NULL call to program 100003 (nfsd), version 3, over TCP 2049. It needs
  no mount and no credentials, and nfsd answers it from the same threads that serve
  real requests, so a wedged nfsd times out here too.
- CIFS: a TCP connect to 445 (the SMB service is accepting connections).
"""

import asyncio
import os
import struct
import time

NFS_PORT, SMB_PORT = 2049, 445
NFS_PROGRAM, NFS_VERSION = 100003, 3
LAST_FRAGMENT = 0x80000000


def nfs_null_call(xid: int) -> bytes:
	"""RPC CALL, NFSv3 procedure 0 (NULL), AUTH_NULL, with TCP record marking."""
	body = struct.pack(
		">IIIIII" + "II" + "II",
		xid,
		0,  # msg_type CALL
		2,  # rpcvers
		NFS_PROGRAM,
		NFS_VERSION,
		0,  # procedure NULL
		0,
		0,  # cred: AUTH_NULL, length 0
		0,
		0,  # verf: AUTH_NULL, length 0
	)
	return struct.pack(">I", LAST_FRAGMENT | len(body)) + body


def parse_nfs_reply(data: bytes, xid: int) -> str | None:
	"""None if the reply is an accepted SUCCESS for our xid, else why not."""
	if len(data) < 4:
		return "short reply"
	body = data[4:]  # strip the record marker
	if len(body) < 12:
		return "short reply"
	rxid, mtype, rstat = struct.unpack(">III", body[:12])
	if rxid != xid or mtype != 1:
		return "not a reply to our call"
	if rstat != 0:
		return "call rejected (MSG_DENIED)"
	# verf: flavor, length, opaque body padded to 4 bytes; then accept_stat
	if len(body) < 20:
		return "short reply"
	vlen = struct.unpack(">I", body[16:20])[0]
	pad = (vlen + 3) & ~3
	off = 20 + pad
	if len(body) < off + 4:
		return "short reply"
	accept = struct.unpack(">I", body[off : off + 4])[0]
	return None if accept == 0 else f"nfsd refused the call (accept_stat {accept})"


async def probe_nfs(host: str, timeout: float = 5.0, port: int = NFS_PORT) -> str | None:
	"""None when nfsd answers NULL within the timeout, else a short reason."""
	xid = int.from_bytes(os.urandom(4), "big")
	try:
		async with asyncio.timeout(timeout):
			reader, writer = await asyncio.open_connection(host, port)
			try:
				writer.write(nfs_null_call(xid))
				await writer.drain()
				marker = await reader.readexactly(4)
				size = struct.unpack(">I", marker)[0] & ~LAST_FRAGMENT
				rest = await reader.readexactly(min(size, 4096))
			finally:
				writer.close()
	except TimeoutError:
		return f"no answer from nfsd on {host}:{port} within {timeout:g} s"
	except (OSError, asyncio.IncompleteReadError) as exc:
		return f"{type(exc).__name__}: {exc}"[:160]
	return parse_nfs_reply(marker + rest, xid)


async def probe_tcp(host: str, port: int, timeout: float = 5.0) -> str | None:
	try:
		async with asyncio.timeout(timeout):
			_, writer = await asyncio.open_connection(host, port)
			writer.close()
	except TimeoutError:
		return f"no answer on {host}:{port} within {timeout:g} s"
	except OSError as exc:
		return f"{type(exc).__name__}: {exc}"[:160]
	return None


async def probe_storages(storages: list[dict], timeout: float = 5.0) -> list[dict]:
	"""One result per NFS/CIFS storage from Proxmox's storage config (/storage, which
	reads config only and never touches the mount, so it can't hang on a dead share).
	Probes run concurrently; a failure is retried once so a single drop isn't news."""

	async def one(st: dict) -> dict:
		kind, server = st.get("type"), st.get("server") or ""
		res = {
			"storage": st.get("storage"),
			"type": kind,
			"server": server,
			"export": st.get("export") or st.get("share") or "",
			"disabled": bool(int(st.get("disable") or 0)),
			"error": None,
			"ms": None,
		}
		if res["disabled"] or not server:
			return res
		start = time.monotonic()
		for _ in range(2):
			err = (
				await probe_nfs(server, timeout)
				if kind == "nfs"
				else await probe_tcp(server, SMB_PORT, timeout)
			)
			if err is None:
				break
		res["error"] = err
		res["ms"] = round((time.monotonic() - start) * 1000)
		return res

	shares = [s for s in storages if s.get("type") in ("nfs", "cifs")]
	return list(await asyncio.gather(*(one(s) for s in shares)))
