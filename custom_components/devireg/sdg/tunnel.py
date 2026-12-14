"""SDG encrypted tunnel: framing plus the CurveCP-style handshake.

Every frame on the wire is a 2-byte big-endian length followed by content.
Encrypted packets start with a magic value and a 4-byte command; the
unencrypted forwarding messages used to open a peer tunnel start with a
one-byte message type followed by protobuf.
"""

from __future__ import annotations

import asyncio
import logging
import os

from nacl.bindings import (
    crypto_box,
    crypto_box_afternm,
    crypto_box_beforenm,
    crypto_box_keypair,
    crypto_box_open,
    crypto_box_open_afternm,
)
from nacl.exceptions import CryptoError

from . import proto
from .errors import ConnectionClosed, PeerTimeout, ProtocolError, SDGError

_LOGGER = logging.getLogger(__name__)

PACKET_MAGIC = b"\xf0\x9f\x90\x9f"

CMD_TELL = b"TELL"
CMD_WELC = b"WELC"
CMD_HELO = b"HELO"
CMD_COOK = b"COOK"
CMD_VOCH = b"VOCH"
CMD_REDY = b"REDY"
CMD_MESG = b"MESG"

# Unencrypted forwarding messages
MSG_FORWARD_REMOTE = 0
MSG_FORWARD_HOLD = 1
MSG_FORWARD_REPLY = 2
MSG_FORWARD_ERROR = 3

FORWARD_REMOTE_MAGIC = 0xF09D8C95
FORWARD_REMOTE_SIGNATURE = "Mdg-NaCl/binary"
FORWARD_SERVER_ERROR = 1
FORWARD_PEER_TIMEOUT = 4

PROTOCOL_VERSION_MAJOR = 1
PROTOCOL_VERSION_MINOR = 0

# Empty license key appended to VOCH when talking to the grid itself,
# replicating the original library: length-prefixed "certificate\0" + 128 zeros.
_GRID_CERTIFICATE = b"\x01" + bytes([11]) + b"certificate\x00" + bytes([128]) + bytes(128)

DEFAULT_TIMEOUT = 15


class Tunnel:
    """One encrypted connection, either to the grid or to a peer via a relay."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        public_key: bytes,
        secret_key: bytes,
        *,
        grid: bool,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._pk = public_key
        self._sk = secret_key
        self._grid = grid
        self._nonce = 0
        self._key: bytes | None = None
        self.remote_key: bytes = bytes(32)
        self.session_key: bytes = bytes(32)
        # We are the client on tunnels we open, the server on calls we accept
        self._send_prefix = b"CurveCP-client-M"
        self._recv_prefix = b"CurveCP-server-M"
        # Accepted calls: the caller's nonces must strictly increase
        self._check_peer_nonce = False
        self._last_peer_nonce = -1

    @classmethod
    async def open(
        cls,
        host: str,
        port: int,
        public_key: bytes,
        secret_key: bytes,
        *,
        grid: bool,
        tunnel_id: bytes | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Tunnel:
        """Connect, optionally request forwarding, and run the handshake."""
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
        tunnel = cls(reader, writer, public_key, secret_key, grid=grid)
        try:
            async with asyncio.timeout(timeout):
                if tunnel_id is not None:
                    await tunnel._forward(tunnel_id)
                await tunnel._handshake()
        except BaseException:
            tunnel.close()
            raise
        return tunnel

    @classmethod
    async def accept(
        cls,
        host: str,
        port: int,
        public_key: bytes,
        secret_key: bytes,
        tunnel_id: bytes,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Tunnel:
        """Join a tunnel someone else called us on, and answer their handshake.

        This is the server side of the handshake that open() runs as client.
        remote_key is the caller's authenticated long-term key.
        """
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
        tunnel = cls(reader, writer, public_key, secret_key, grid=False)
        tunnel._send_prefix = b"CurveCP-server-M"
        tunnel._recv_prefix = b"CurveCP-client-M"
        tunnel._check_peer_nonce = True
        try:
            async with asyncio.timeout(timeout):
                await tunnel._forward(tunnel_id)
                await tunnel._answer_handshake()
        except BaseException:
            tunnel.close()
            raise
        return tunnel

    # Framing

    async def _read_frame(self) -> bytes:
        try:
            header = await self._reader.readexactly(2)
            return await self._reader.readexactly(int.from_bytes(header, "big"))
        except (asyncio.IncompleteReadError, ConnectionResetError) as err:
            raise ConnectionClosed("Peer closed the connection") from err

    def _write_frame(self, content: bytes) -> None:
        self._writer.write(len(content).to_bytes(2, "big") + content)

    def _write_packet(self, command: bytes, payload: bytes) -> None:
        self._write_frame(PACKET_MAGIC + command + payload)

    async def _read_packet(self) -> tuple[bytes, bytes]:
        frame = await self._read_frame()
        if len(frame) < 8 or frame[:4] != PACKET_MAGIC:
            raise ProtocolError(f"Invalid packet: {frame[:16].hex()}")
        return frame[4:8], frame[8:]

    async def _expect(self, command: bytes) -> bytes:
        received, payload = await self._read_packet()
        if received != command:
            raise ProtocolError(f"Expected {command!r}, got {received!r}")
        return payload

    def _next_nonce(self, prefix: bytes) -> bytes:
        nonce = prefix + self._nonce.to_bytes(8, "big")
        self._nonce += 1
        return nonce

    # Connection setup

    async def _forward(self, tunnel_id: bytes) -> None:
        """Ask the relay to connect us to the peer, sent before encryption starts."""
        request = proto.encode(
            [
                (1, proto.FIXED32, FORWARD_REMOTE_MAGIC),
                (2, proto.VARINT, PROTOCOL_VERSION_MAJOR),
                (3, proto.VARINT, PROTOCOL_VERSION_MINOR),
                (4, proto.LENGTH, tunnel_id),
                (5, proto.LENGTH, FORWARD_REMOTE_SIGNATURE),
            ]
        )
        self._write_frame(bytes([MSG_FORWARD_REMOTE]) + request)
        await self._writer.drain()

        while True:
            frame = await self._read_frame()
            if not frame:
                continue
            msg_type, body = frame[0], frame[1:]
            if msg_type == MSG_FORWARD_HOLD:
                # Sometimes sent before the reply; meaning unknown, ignored.
                continue
            if msg_type == MSG_FORWARD_REPLY:
                signature = proto.decode(body).get(1, b"").decode()
                if signature != FORWARD_REMOTE_SIGNATURE:
                    raise ProtocolError(f"Wrong forwarding signature {signature}")
                return
            if msg_type == MSG_FORWARD_ERROR:
                code = proto.decode(body).get(1)
                if code == FORWARD_PEER_TIMEOUT:
                    raise PeerTimeout("Peer did not answer (offline or too many connections)")
                raise SDGError(f"Forwarding failed with code {code}")
            raise ProtocolError(f"Unexpected forwarding message {msg_type}")

    async def _handshake(self) -> None:
        self._write_packet(CMD_TELL, b"")
        await self._writer.drain()

        welc = await self._expect(CMD_WELC)
        self.remote_key = welc[:32]
        temp_pk, temp_sk = crypto_box_keypair()

        nonce = self._next_nonce(b"CurveCP-client-H")
        hello = crypto_box(bytes(64), nonce, self.remote_key, temp_sk)
        self._write_packet(CMD_HELO, temp_pk + nonce[16:] + hello)
        await self._writer.drain()

        cook = await self._expect(CMD_COOK)
        try:
            plain = crypto_box_open(
                cook[16:], b"CurveCPK" + cook[:16], self.remote_key, temp_sk
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt COOK") from err
        server_short_pk, cookie = plain[:32], plain[32:128]
        self._key = crypto_box_beforenm(server_short_pk, temp_sk)
        self.session_key = self._key

        vouch_nonce = b"CurveCPV" + os.urandom(16)
        inner = crypto_box(temp_pk, vouch_nonce, self.remote_key, self._sk)
        outer = self._pk + vouch_nonce[8:] + inner
        outer += _GRID_CERTIFICATE if self._grid else b"\x00"
        nonce = self._next_nonce(b"CurveCP-client-I")
        box = crypto_box_afternm(outer, nonce, self._key)
        self._write_packet(CMD_VOCH, cookie + nonce[16:] + box)
        await self._writer.drain()

        redy = await self._expect(CMD_REDY)
        # The payload carries the peer's license certificate, which we ignore.
        self._decrypt(redy, b"CurveCP-server-R")

    async def _answer_handshake(self) -> None:
        command, payload = await self._read_packet()
        if command == CMD_TELL:
            self._write_packet(CMD_WELC, self._pk)
            await self._writer.drain()
            command, payload = await self._read_packet()

        # HELO: the caller's short-term key, a nonce and a box of zeros
        if command != CMD_HELO or len(payload) < 32 + 8 + 80:
            raise ProtocolError(f"Expected HELO, got {command!r}")
        client_short = payload[:32]
        helo_nonce = payload[32:40]
        try:
            crypto_box_open(
                payload[40:120], b"CurveCP-client-H" + helo_nonce, client_short, self._sk
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt HELO") from err
        self._accept_peer_nonce(helo_nonce)

        # COOK: our short-term key and a cookie, boxed with our long-term key
        server_short_pk, server_short_sk = crypto_box_keypair()
        cookie = os.urandom(96)
        cook_nonce = os.urandom(16)
        box = crypto_box(
            server_short_pk + cookie, b"CurveCPK" + cook_nonce, client_short, self._sk
        )
        self._write_packet(CMD_COOK, cook_nonce + box)
        await self._writer.drain()

        # VOCH: the cookie, then the caller's long-term key vouching for the short-term one
        command, payload = await self._read_packet()
        if command != CMD_VOCH or len(payload) < 96 + 8 + 16 + 32 + 16 + 48:
            raise ProtocolError(f"Expected VOCH, got {command!r}")
        if payload[:96] != cookie:
            raise ProtocolError("VOCH carries a wrong cookie")
        self._key = crypto_box_beforenm(client_short, server_short_sk)
        self.session_key = self._key
        voch_nonce = payload[96:104]
        try:
            vouch = crypto_box_open_afternm(
                payload[104:], b"CurveCP-client-I" + voch_nonce, self._key
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt VOCH") from err
        self._accept_peer_nonce(voch_nonce)
        client_long = vouch[:32]
        try:
            vouched = crypto_box_open(
                vouch[48:96], b"CurveCPV" + vouch[32:48], client_long, self._sk
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt the vouch") from err
        if vouched != client_short:
            raise ProtocolError("VOCH does not vouch for the HELO key")
        self.remote_key = client_long

        # REDY with one zero byte: the iOS app drops the call if REDY is empty
        nonce = self._next_nonce(b"CurveCP-server-R")
        self._write_packet(CMD_REDY, nonce[16:] + crypto_box_afternm(b"\x00", nonce, self._key))
        await self._writer.drain()

    def _accept_peer_nonce(self, nonce: bytes) -> None:
        value = int.from_bytes(nonce, "big")
        if value <= self._last_peer_nonce:
            raise ProtocolError("Replayed or out-of-order packet")
        self._last_peer_nonce = value

    def _decrypt(self, payload: bytes, prefix: bytes) -> bytes:
        assert self._key is not None
        try:
            return crypto_box_open_afternm(payload[8:], prefix + payload[:8], self._key)
        except CryptoError as err:
            raise ProtocolError("Decryption failed") from err

    # Data

    async def send(self, data: bytes) -> None:
        """Send one encrypted message."""
        assert self._key is not None
        nonce = self._next_nonce(self._send_prefix)
        plain = len(data).to_bytes(2, "big") + data
        box = crypto_box_afternm(plain, nonce, self._key)
        self._write_packet(CMD_MESG, nonce[16:] + box)
        await self._writer.drain()

    async def recv(self) -> bytes:
        """Receive the next encrypted message."""
        while True:
            command, payload = await self._read_packet()
            if command == CMD_MESG:
                plain = self._decrypt(payload, self._recv_prefix)
                if self._check_peer_nonce:
                    self._accept_peer_nonce(payload[:8])
                size = int.from_bytes(plain[:2], "big")
                return plain[2 : 2 + size]
            _LOGGER.debug("Ignoring unexpected packet %r", command)

    def close(self) -> None:
        self._writer.close()

    @property
    def closed(self) -> bool:
        return self._writer.is_closing()
