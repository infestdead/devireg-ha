"""In-process fake of the SDG grid and a DEVIreg thermostat, for tests.

Implements the server side of the handshake so the client is exercised
end to end over real sockets. It mirrors our reading of OpenSDG; it cannot
prove compatibility with Danfoss's servers.
"""

from __future__ import annotations

import asyncio
import json
import os

from nacl.bindings import (
    crypto_box,
    crypto_box_afternm,
    crypto_box_beforenm,
    crypto_box_keypair,
    crypto_box_open,
    crypto_box_open_afternm,
)

from custom_components.devireg.sdg import proto
from custom_components.devireg.sdg.tunnel import PACKET_MAGIC, Tunnel


class ServerTunnel:
    """Server side of one SDG connection."""

    def __init__(self, reader, writer, keypair):
        self.reader, self.writer = reader, writer
        self.pk, self.sk = keypair
        self.nonce = 0
        self.key = None
        self.client_pk = None
        self.had_certificate = None

    async def frame(self) -> bytes:
        size = int.from_bytes(await self.reader.readexactly(2), "big")
        return await self.reader.readexactly(size)

    def write_frame(self, content: bytes) -> None:
        self.writer.write(len(content).to_bytes(2, "big") + content)

    def write_packet(self, cmd: bytes, payload: bytes) -> None:
        self.write_frame(PACKET_MAGIC + cmd + payload)

    async def packet(self, expect: bytes) -> bytes:
        frame = await self.frame()
        assert frame[:4] == PACKET_MAGIC, frame
        assert frame[4:8] == expect, (frame[4:8], expect)
        return frame[8:]

    def next_nonce(self, prefix: bytes) -> bytes:
        self.nonce += 1
        return prefix + self.nonce.to_bytes(8, "big")

    async def handshake(self) -> None:
        await self.packet(b"TELL")
        self.write_packet(b"WELC", self.pk)

        helo = await self.packet(b"HELO")
        temp_pk, n, box = helo[:32], helo[32:40], helo[40:]
        assert crypto_box_open(box, b"CurveCP-client-H" + n, temp_pk, self.sk) == bytes(64)

        short_pk, short_sk = crypto_box_keypair()
        cookie = os.urandom(96)
        n16 = os.urandom(16)
        self.write_packet(b"COOK", n16 + crypto_box(short_pk + cookie, b"CurveCPK" + n16, temp_pk, self.sk))

        voch = await self.packet(b"VOCH")
        assert voch[:96] == cookie
        self.key = crypto_box_beforenm(temp_pk, short_sk)
        outer = crypto_box_open_afternm(voch[104:], b"CurveCP-client-I" + voch[96:104], self.key)
        self.client_pk = outer[:32]
        inner = crypto_box_open(outer[96 - 48 : 96], b"CurveCPV" + outer[32:48], self.client_pk, self.sk)
        assert inner == temp_pk
        self.had_certificate = outer[96] == 1

        n = self.next_nonce(b"CurveCP-server-R")
        self.write_packet(b"REDY", n[16:] + crypto_box_afternm(b"\x00", n, self.key))
        await self.writer.drain()

    async def send(self, data: bytes) -> None:
        n = self.next_nonce(b"CurveCP-server-M")
        plain = len(data).to_bytes(2, "big") + data
        self.write_packet(b"MESG", n[16:] + crypto_box_afternm(plain, n, self.key))
        await self.writer.drain()

    async def recv(self) -> bytes:
        payload = await self.packet(b"MESG")
        plain = crypto_box_open_afternm(payload[8:], b"CurveCP-client-M" + payload[:8], self.key)
        return plain[2 : 2 + int.from_bytes(plain[:2], "big")]


class FakeThermostat:
    """Answers on the relay port as a DEVIreg Smart thermostat."""

    def __init__(self, initial: bytes):
        self.keypair = crypto_box_keypair()
        self.initial = initial
        self.received: list[bytes] = []
        self.got_data = asyncio.Event()

    @property
    def peer_id(self) -> str:
        return self.keypair[0].hex()

    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        frame = await tunnel.frame()
        assert frame[0] == 0  # MSG_FORWARD_REMOTE
        fields = proto.decode(frame[1:])
        assert fields[5] == b"Mdg-NaCl/binary"
        tunnel.write_frame(b"\x01")  # FORWARD_HOLD, should be ignored
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        assert tunnel.had_certificate is False
        await tunnel.send(b"\x00" + self.initial)  # leading garbage byte quirk
        try:
            while True:
                self.received.append(await tunnel.recv())
                self.got_data.set()
        except asyncio.IncompleteReadError:
            pass


class FakePhone(FakeThermostat):
    """A DEVIsmart app that reads the house request and then hangs up.

    With a house, it hangs up only on the first hang_ups requests and then
    answers with the house in chunked form.
    """

    def __init__(self, house: dict | None = None, hang_ups: int = 0, silent: bool = False):
        super().__init__(b"")
        self.house = house
        self.hang_ups = hang_ups
        # Keep the tunnel open and never answer, like the app in issue #2
        self.silent = silent

    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        frame = await tunnel.frame()
        assert frame[0] == 0  # MSG_FORWARD_REMOTE
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        self.received.append(await tunnel.recv())
        self.got_data.set()
        if self.silent:
            try:
                await reader.read()
            finally:
                writer.close()
            return
        if self.house is not None and len(self.received) > self.hang_ups:
            body = json.dumps(self.house).encode()
            await tunnel.send(bytes(4) + len(body).to_bytes(4, "little") + body[:10])
            await tunnel.send(body[10:])
            await writer.drain()
        writer.close()


class _PhoneClientTunnel(Tunnel):
    """Our own client handshake, used by the fake iPhone to call us. Keeps REDY."""

    redy: bytes | None = None

    def _decrypt(self, payload: bytes, prefix: bytes) -> bytes:
        plain = super()._decrypt(payload, prefix)
        if prefix == b"CurveCP-server-R":
            self.redy = plain
        return plain


class FakeIPhone(FakePhone):
    """The iOS app: hangs up on our request, and instead calls us back.

    The grid passes the call on only if we registered the phone as a pairing
    (message 22), like the real grid does. The call is dropped unless REDY
    holds a single zero byte, like the real app does.
    """

    def __init__(self, house: dict):
        super().__init__(house)
        self.redy: bytes | None = None
        self.answered = asyncio.Event()

    async def handle(self, reader, writer) -> None:
        # Our outgoing call: read the request and hang up without an answer
        tunnel = ServerTunnel(reader, writer, self.keypair)
        await tunnel.frame()
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        self.received.append(await tunnel.recv())
        writer.close()

    async def handle_callback(self, reader, writer) -> None:
        """The relay end of the phone's own call to us."""
        frame = int.from_bytes(await reader.readexactly(2), "big")
        request = await reader.readexactly(frame)
        assert request[0] == 0  # MSG_FORWARD_REMOTE from the accepting side
        assert proto.decode(request[1:])[4] == b"callback"
        writer.write(b"\x00\x01\x01")  # FORWARD_HOLD, keep waiting
        reply = b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")])
        writer.write(len(reply).to_bytes(2, "big") + reply)
        tunnel = _PhoneClientTunnel(reader, writer, self.keypair[0], self.keypair[1], grid=False)
        try:
            await tunnel._handshake()
            self.redy = tunnel.redy
            if tunnel.redy != b"\x00":
                return
            self.received.append(await tunnel.recv())
            body = json.dumps(self.house).encode()
            await tunnel.send(bytes(4) + len(body).to_bytes(4, "little") + body[:10])
            await tunnel.send(body[10:])
            self.answered.set()
        finally:
            writer.close()


class FakeGrid:
    """A grid server that forwards CALL_REMOTE to one fake thermostat."""

    def __init__(self, thermostat: FakeThermostat):
        self.keypair = crypto_box_keypair()
        self.thermostat = thermostat
        self.calls: list[dict] = []
        self.pings = 0
        self.refuse_calls = 0
        # When set, the phone calls the client back with this protocol on CALL_REMOTE
        self.call_back_protocol: str | None = None
        self.call_replies: list[dict] = []
        # Peer IDs we registered with message 22, in order
        self.pairings: list[list[bytes]] = []
        # Before the iPhone's call, have a stranger call us first
        self.stranger_calls_first = False

    async def start(self) -> list[tuple[str, int]]:
        self._grid = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self._relay = await asyncio.start_server(self.thermostat.handle, "127.0.0.1", 0)
        self.relay_port = self._relay.sockets[0].getsockname()[1]
        self._callback_relay = None
        if isinstance(self.thermostat, FakeIPhone):
            self._callback_relay = await asyncio.start_server(
                self.thermostat.handle_callback, "127.0.0.1", 0
            )
            self.callback_port = self._callback_relay.sockets[0].getsockname()[1]
        return [("127.0.0.1", self._grid.sockets[0].getsockname()[1])]

    async def stop(self) -> None:
        self._grid.close()
        self._relay.close()
        if self._callback_relay:
            self._callback_relay.close()

    def _incoming_call(self, call_id: int, peer_id: str, port: int, tunnel_id: bytes) -> bytes:
        server = proto.encode([(1, proto.LENGTH, "127.0.0.1"), (2, proto.VARINT, port)])
        peer = proto.encode(
            [(3, proto.LENGTH, peer_id), (4, proto.LENGTH, server), (5, proto.LENGTH, tunnel_id)]
        )
        call = proto.encode(
            [(1, proto.VARINT, call_id), (2, proto.LENGTH, peer), (3, proto.LENGTH, "dominion-configuration-1.0")]
        )
        return b"\x0c" + call

    async def _iphone_calls_back(self, tunnel) -> None:
        await asyncio.sleep(0.05)  # the app calls about 20 ms after the pairing result
        if self.stranger_calls_first:
            await tunnel.send(self._incoming_call(8, "ee" * 32, self.callback_port, b"stranger"))
        await tunnel.send(self._incoming_call(9, self.thermostat.peer_id, self.callback_port, b"callback"))

    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        await tunnel.handshake()
        assert tunnel.had_certificate is True
        try:
            while True:
                data = await tunnel.recv()
                msg_type, fields = data[0], proto.decode(data[1:])
                if msg_type == 1:  # PROTOCOL_VERSION
                    await tunnel.send(data)
                elif msg_type == 4:  # PING
                    self.pings += 1
                    await tunnel.send(b"\x05" + proto.encode([(1, proto.VARINT, fields[1])]))
                elif msg_type == 13:  # INCOMING_CALL_REPLY
                    self.call_replies.append(fields)
                elif msg_type == 22:  # PAIRINGS
                    peers = _repeated(data[1:], 2)
                    self.pairings.append(peers)
                    await tunnel.send(b"\x15" + proto.encode([(1, proto.VARINT, fields.get(1, 0))]))
                    if (
                        isinstance(self.thermostat, FakeIPhone)
                        and bytes.fromhex(self.thermostat.peer_id) in peers
                    ):
                        asyncio.get_running_loop().create_task(self._iphone_calls_back(tunnel))
                elif msg_type == 10:  # CALL_REMOTE
                    self.calls.append(fields)
                    if self.call_back_protocol is not None:
                        caller = proto.encode([(3, proto.LENGTH, self.thermostat.peer_id)])
                        call = proto.encode(
                            [
                                (1, proto.VARINT, 7),
                                (2, proto.LENGTH, caller),
                                (3, proto.LENGTH, self.call_back_protocol),
                            ]
                        )
                        await tunnel.send(b"\x0c" + call)
                    if len(self.calls) <= self.refuse_calls:
                        reply = proto.encode([(1, proto.VARINT, fields[1]), (2, proto.VARINT, 1)])
                        await tunnel.send(b"\x0b" + reply)
                        continue
                    server = proto.encode([(1, proto.LENGTH, "127.0.0.1"), (2, proto.VARINT, self.relay_port)])
                    peer = proto.encode([(3, proto.LENGTH, fields[2]), (4, proto.LENGTH, server), (5, proto.LENGTH, b"tunnel")])
                    reply = proto.encode([(1, proto.VARINT, fields[1]), (2, proto.VARINT, 0), (3, proto.LENGTH, peer)])
                    await tunnel.send(b"\x0b" + reply)
        except asyncio.IncompleteReadError:
            pass


def _repeated(data: bytes, number: int) -> list[bytes]:
    """All values of a repeated length-delimited field (proto.decode keeps the last)."""
    values, pos = [], 0

    def varint() -> int:
        nonlocal pos
        result = shift = 0
        while True:
            byte = data[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    while pos < len(data):
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            varint()
        elif wire == 2:
            size = varint()
            if field == number:
                values.append(data[pos : pos + size])
            pos += size
        elif wire == 5:
            pos += 4
        else:
            pos += 8
    return values
