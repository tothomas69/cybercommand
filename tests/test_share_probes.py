"""Share probes: a wedged nfsd must time out here, not inside Proxmox's API."""

import asyncio
import struct

from cybernet.collectors import health, shares


def accepted_reply(xid: int, accept: int = 0) -> bytes:
	body = struct.pack(">IIIIII", xid, 1, 0, 0, 0, accept)  # REPLY, ACCEPTED, AUTH_NULL verf
	return struct.pack(">I", shares.LAST_FRAGMENT | len(body)) + body


async def fake_nfsd(answer: bool):
	async def handle(reader, writer):
		marker = await reader.readexactly(4)
		call = await reader.readexactly(struct.unpack(">I", marker)[0] & ~shares.LAST_FRAGMENT)
		xid, _, rpcv, prog, vers, proc = struct.unpack(">IIIIII", call[:24])
		assert (rpcv, prog, vers, proc) == (2, 100003, 3, 0)  # NFSv3 NULL
		if answer:
			writer.write(accepted_reply(xid))
			await writer.drain()
		else:
			await asyncio.sleep(1)  # accepts the connection, never answers: wedged
		writer.close()

	server = await asyncio.start_server(handle, "127.0.0.1", 0)
	return server, server.sockets[0].getsockname()[1]


async def test_healthy_nfsd_answers_null():
	server, port = await fake_nfsd(answer=True)
	async with server:
		assert await shares.probe_nfs("127.0.0.1", timeout=2, port=port) is None


async def test_wedged_nfsd_times_out():
	server, port = await fake_nfsd(answer=False)
	async with server:
		err = await shares.probe_nfs("127.0.0.1", timeout=0.3, port=port)
	assert "no answer from nfsd" in err


async def test_nothing_listening_is_an_error():
	err = await shares.probe_nfs("127.0.0.1", timeout=1, port=1)
	assert err and "ConnectionRefused" in err


def test_reply_parsing():
	assert shares.parse_nfs_reply(accepted_reply(7), 7) is None
	assert "not a reply" in shares.parse_nfs_reply(accepted_reply(8), 7)
	assert "accept_stat 2" in shares.parse_nfs_reply(accepted_reply(7, accept=2), 7)


async def test_disabled_and_local_storages_are_not_probed(monkeypatch):
	calls = []

	async def fake(host, timeout=5.0, port=2049):
		calls.append(host)
		return None

	monkeypatch.setattr(shares, "probe_nfs", fake)
	out = await shares.probe_storages(
		[
			{"storage": "local", "type": "dir"},
			{
				"storage": "terramaster-backups",
				"type": "nfs",
				"server": "10.0.0.252",
				"export": "/Volume5/backups",
				"disable": 1,
			},
			{"storage": "media", "type": "nfs", "server": "10.0.0.9", "export": "/m"},
		]
	)
	assert calls == ["10.0.0.9"] and [o["storage"] for o in out] == ["terramaster-backups", "media"]


class Cfg:
	storage_warn_pct, storage_alert_pct, disk_temp_warn_c, backup_stuck_hours = 85, 95, 55, 4


def test_share_issues():
	data = {
		"shares": {
			"PVE": [
				{
					"storage": "media",
					"type": "nfs",
					"server": "10.0.0.9",
					"export": "/m",
					"disabled": False,
					"error": "no answer from nfsd on 10.0.0.9:2049 within 5 s",
				},
				{
					"storage": "terramaster-backups",
					"type": "nfs",
					"server": "10.0.0.252",
					"export": "/Volume5/backups",
					"disabled": True,
					"error": None,
				},
			]
		}
	}
	out = health.health_issues(data, None, Cfg, "UTC")
	dead = out["share:PVE:media"]
	assert dead["level"] == "alert" and "pvesm set media --disable 1" in dead["message"]
	off = out["share-disabled:PVE:terramaster-backups"]
	assert off["level"] == "warn" and "--disable 0" in off["message"]
