"""Grid connection: the control channel used to reach peers and to pair."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha512
import json
import logging
import os
import random
import socket
import time
from typing import Any

from nacl.bindings import crypto_scalarmult, crypto_scalarmult_base

from . import proto
from .crypto import xsalsa20_xor
from .errors import (
    ConnectionClosed,
    ConnectionRefused,
    PairingFailed,
    PeerSilent,
    ProtocolError,
    SDGError,
)
from .tunnel import DEFAULT_TIMEOUT, PROTOCOL_VERSION_MAJOR, PROTOCOL_VERSION_MINOR, Tunnel

_LOGGER = logging.getLogger(__name__)

# The grid servers are looked up by name at every connection, so new or
# moved servers are picked up without a release.
GRID_HOSTNAME = "mdg-danfoss.hosted.trifork.com"
GRID_PORT = 443
DNS_TIMEOUT = 5
# How long one grid server gets to accept us before we try the next
SERVER_TIMEOUT = 5

MSG_PROTOCOL_VERSION = 1
MSG_PING = 4
MSG_PONG = 5
MSG_CALL_REMOTE = 10
MSG_REMOTE_REPLY = 11
MSG_INCOMING_CALL = 12
MSG_INCOMING_CALL_REPLY = 13
MSG_PAIR_REMOTE = 32
MSG_PAIR_REMOTE_REPLY = 33
# The list of peers that may call us, and the grid's confirmation
MSG_PAIRINGS_REPLY = 21
MSG_PAIRINGS = 22

MSG_PAIRING_CHALLENGE = 3
MSG_PAIRING_RESPONSE = 4
MSG_PAIRING_RESULT = 5

PROTOCOL_VERSION_MAGIC = 0xF09D8CA8
PING_INTERVAL = 30
MIN_OTP_LENGTH = 7

PROTOCOL_DOMINION = "dominion-1.0"
PROTOCOL_CONFIGURATION = "dominion-configuration-1.0"

# Waits between attempts to fetch the house from the phone. Right after
# pairing the relay or the app often turns the first call down.
CONFIG_RETRY_DELAYS = (1, 2, 3, 4)
# How long to wait in total for the house after pairing
CONFIG_TIMEOUT = 60
# How long to wait for the app to call us with the house (the iOS app does)
INCOMING_CALL_TIMEOUT = 30
# Calls we keep waiting while pairing; anything beyond is refused
MAX_PENDING_CALLS = 4


@dataclass
class IncomingCall:
    """A call another peer makes to us through the grid (message 12)."""

    call_id: int
    peer_id: str
    protocol: str
    host: str
    port: int
    tunnel_id: bytes

    @classmethod
    def decode(cls, body: bytes) -> IncomingCall:
        fields = proto.decode(body)
        peer: dict[int, Any] = {}
        server: dict[int, Any] = {}
        try:
            peer = proto.decode(fields.get(2, b""))
            server = proto.decode(peer.get(4, b""))
        except ValueError:
            pass
        return cls(
            call_id=fields.get(1, 0),
            peer_id=bytes(peer.get(3, b"")).decode(errors="replace").strip().lower(),
            protocol=bytes(fields.get(3, b"")).decode(errors="replace"),
            host=bytes(server.get(1, b"")).decode(errors="replace"),
            port=server.get(2, 0),
            tunnel_id=bytes(peer.get(5, b"")),
        )


async def resolve_servers() -> list[tuple[str, int]]:
    """Look up the grid servers (IPv4) without blocking the event loop."""
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                GRID_HOSTNAME, GRID_PORT, family=socket.AF_INET, type=socket.SOCK_STREAM
            ),
            DNS_TIMEOUT,
        )
    except (OSError, TimeoutError) as err:
        raise SDGError(f"Could not look up the Danfoss grid servers ({GRID_HOSTNAME}): {err}") from err
    servers = list(dict.fromkeys((info[4][0], GRID_PORT) for info in infos))
    if not servers:
        raise SDGError(f"Could not look up the Danfoss grid servers ({GRID_HOSTNAME}): no addresses")
    _LOGGER.debug("%s has %d grid servers", GRID_HOSTNAME, len(servers))
    return servers


def generate_private_key() -> bytes:
    """Create a new long-term Curve25519 secret key."""
    return os.urandom(32)


def public_key(private_key: bytes) -> bytes:
    """Our peer ID is the public key matching the private key."""
    return crypto_scalarmult_base(private_key)


def pairing_response(
    otp: str, my_key: bytes, peer_key: bytes, session_key: bytes, challenge: bytes
) -> tuple[bytes, bytes]:
    """Answer MSG_PAIRING_CHALLENGE; returns (response, expected result)."""
    if len(challenge) < 97:
        raise ProtocolError("Short pairing challenge")
    x, nonce, y = challenge[1:33], challenge[33:65], challenge[65:97]

    digest = sha512(otp.encode() + my_key + peer_key).digest()
    key = sha512(digest + nonce).digest()
    unmasked = xsalsa20_xor(y, nonce[:24], key[:32])
    p1 = crypto_scalarmult(unmasked, crypto_scalarmult_base(session_key))

    rnd = os.urandom(32)
    response_x = crypto_scalarmult(rnd, p1)
    shared = crypto_scalarmult(rnd, x)
    response_y = sha512(sha512(x).digest() + shared).digest()[:32]
    expected = sha512(sha512(response_x).digest() + shared).digest()[:32]
    return bytes([MSG_PAIRING_RESPONSE]) + response_x + response_y, expected


class Grid:
    """Connection to the Danfoss SecureDeviceGrid."""

    def __init__(
        self,
        private_key: bytes,
        servers: list[tuple[str, int]] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self._sk = private_key
        self._pk = public_key(private_key)
        # None: look the servers up by DNS at each connection
        self._servers = servers
        self._on_disconnect = on_disconnect
        self._tunnel: Tunnel | None = None
        self._tasks: list[asyncio.Task] = []
        self._requests: dict[int, asyncio.Future[dict[int, Any]]] = {}
        self._request_id = 0
        self._ping_seq = 0
        self._ping_delay: int | None = None
        self._last_ping = 0.0
        self._connected: asyncio.Future[None] | None = None
        # Calls other peers made to us, as (peer ID, protocol)
        self.incoming_calls: list[tuple[str, str]] = []
        # Calls waiting for an answer while pairing; None = not accepting calls
        self._calls: asyncio.Queue[IncomingCall] | None = None
        self._pairings_seq = 0
        # Why each attempt of the last fetch_house_config failed
        self.config_errors: list[str] = []
        self._config_request_sent = False

    @property
    def peer_id(self) -> bytes:
        return self._pk

    @property
    def connected(self) -> bool:
        return self._tunnel is not None and not self._tunnel.closed

    async def connect(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Connect to one of the grid servers, trying them in random order."""
        servers = list(self._servers) if self._servers else await resolve_servers()
        random.shuffle(servers)
        last_error: Exception | None = None
        for host, port in servers:
            try:
                self._tunnel = await Tunnel.open(
                    host, port, self._pk, self._sk, grid=True, timeout=min(timeout, SERVER_TIMEOUT)
                )
                _LOGGER.debug("Connected to grid server %s:%s", host, port)
                break
            except (OSError, TimeoutError, SDGError) as err:
                _LOGGER.debug("Grid server %s:%s failed: %s", host, port, err)
                last_error = err
        else:
            raise SDGError(f"No grid server reachable: {last_error}")

        loop = asyncio.get_running_loop()
        self._connected = loop.create_future()
        self._tasks = [loop.create_task(self._reader())]
        version = proto.encode(
            [
                (1, proto.FIXED32, PROTOCOL_VERSION_MAGIC),
                (2, proto.VARINT, PROTOCOL_VERSION_MAJOR),
                (3, proto.VARINT, PROTOCOL_VERSION_MINOR),
            ]
        )
        try:
            await self._send(MSG_PROTOCOL_VERSION, version)
            # Connected once the first PING (sent after version exchange) is answered
            await asyncio.wait_for(asyncio.shield(self._connected), timeout)
        except BaseException:
            await self.close()
            raise
        self._tasks.append(loop.create_task(self._pinger()))

    async def close(self) -> None:
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._tasks = []
        if self._tunnel:
            self._tunnel.close()
            self._tunnel = None
        for future in self._requests.values():
            if not future.done():
                future.set_exception(SDGError("Grid connection closed"))
        self._requests.clear()

    async def register_pairings(self, peer_ids: list[bytes]) -> None:
        """Tell the grid which peers may call us.

        The grid only forwards a call from a peer on this list, and the iOS
        app delivers the house by calling us right after pairing (issue #2).
        """
        fields: list[tuple[int, int, Any]] = [(1, proto.VARINT, self._pairings_seq)]
        fields += [(2, proto.LENGTH, peer_id) for peer_id in peer_ids]
        self._pairings_seq += 1
        await self._send(MSG_PAIRINGS, proto.encode(fields))

    async def _reply_to_call(self, call: IncomingCall, accept: bool) -> None:
        reply = proto.encode([(1, proto.VARINT, call.call_id), (2, proto.VARINT, int(accept))])
        await self._send(MSG_INCOMING_CALL_REPLY, reply)
        _LOGGER.debug(
            "%s the call from %s… (%s)",
            "Accepted" if accept else "Refused",
            call.peer_id[:8],
            call.protocol,
        )

    def _start_accepting_calls(self) -> None:
        self._calls = asyncio.Queue(MAX_PENDING_CALLS)

    async def _stop_accepting_calls(self) -> None:
        """Refuse calls still waiting, so callers get an answer instead of a timeout."""
        calls, self._calls = self._calls, None
        while calls is not None and not calls.empty():
            call = calls.get_nowait()
            try:
                await self._reply_to_call(call, accept=False)
            except (OSError, SDGError):
                pass

    async def _send(self, msg_type: int, body: bytes) -> None:
        if not self._tunnel:
            raise SDGError("Grid is not connected")
        await self._tunnel.send(bytes([msg_type]) + body)

    async def _ping(self) -> None:
        fields = [(1, proto.VARINT, self._ping_seq)]
        if self._ping_delay is not None:
            fields.append((2, proto.VARINT, self._ping_delay))
        self._ping_seq += 1
        self._last_ping = time.monotonic()
        await self._send(MSG_PING, proto.encode(fields))

    async def _pinger(self) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL)
            await self._ping()

    async def _reader(self) -> None:
        assert self._tunnel
        try:
            while True:
                await self._handle(await self._tunnel.recv())
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Grid connection lost: %s", err)
            if self._connected and not self._connected.done():
                self._connected.set_exception(SDGError(f"Grid handshake failed: {err}"))
            await self.close()
            if self._on_disconnect:
                self._on_disconnect()

    async def _handle(self, data: bytes) -> None:
        if not data:
            return
        msg_type, body = data[0], data[1:]
        if msg_type == MSG_PROTOCOL_VERSION:
            fields = proto.decode(body)
            if fields.get(1) != PROTOCOL_VERSION_MAGIC or (
                fields.get(2),
                fields.get(3),
            ) != (PROTOCOL_VERSION_MAJOR, PROTOCOL_VERSION_MINOR):
                raise ProtocolError(f"Unsupported grid protocol {fields}")
            await self._ping()
        elif msg_type == MSG_PONG:
            if proto.decode(body).get(1) == self._ping_seq - 1:
                self._ping_delay = int((time.monotonic() - self._last_ping) * 1000)
            if self._connected and not self._connected.done():
                self._connected.set_result(None)
        elif msg_type in (MSG_REMOTE_REPLY, MSG_PAIR_REMOTE_REPLY):
            fields = proto.decode(body)
            future = self._requests.pop(fields.get(1, -1), None)
            if future and not future.done():
                future.set_result(fields)
        elif msg_type == MSG_INCOMING_CALL:
            call = IncomingCall.decode(body)
            self.incoming_calls.append((call.peer_id, call.protocol))
            _LOGGER.debug(
                "Incoming call from %s… (%s)", call.peer_id[:8], call.protocol
            )
            if self._calls is None:
                # Not pairing: leave it unanswered, like opensdg_java
                return
            try:
                self._calls.put_nowait(call)
            except asyncio.QueueFull:
                await self._reply_to_call(call, accept=False)
        elif msg_type == MSG_PAIRINGS_REPLY:
            _LOGGER.debug("The grid confirmed the list of pairings")
        else:
            _LOGGER.debug("Unhandled grid message %s: %s", msg_type, body.hex())

    async def _request(
        self, msg_type: int, fields: list[tuple[int, int, Any]], timeout: float
    ) -> tuple[str, int, bytes]:
        """Send a call/pair request; return the relay (host, port, tunnel id)."""
        request_id = self._request_id
        self._request_id += 1
        future = asyncio.get_running_loop().create_future()
        self._requests[request_id] = future
        await self._send(
            msg_type, proto.encode([(1, proto.VARINT, request_id), *fields])
        )
        try:
            reply = await asyncio.wait_for(future, timeout)
        finally:
            self._requests.pop(request_id, None)

        if reply.get(2, 0) != 0 or 3 not in reply:
            raise ConnectionRefused(f"Grid refused the connection (code {reply.get(2)})")
        peer = proto.decode(reply[3])
        server = proto.decode(peer[4])
        return server[1].decode(), server[2], peer[5]

    async def connect_to_peer(
        self,
        peer_id: bytes,
        protocol: str,
        timeout: float = DEFAULT_TIMEOUT,
        verify_peer: bool = True,
    ) -> Tunnel:
        """Open a tunnel to a peer (thermostat or phone).

        With verify_peer, the key the peer presents must equal peer_id.
        """
        host, port, tunnel_id = await self._request(
            MSG_CALL_REMOTE,
            [(2, proto.LENGTH, peer_id.hex()), (3, proto.LENGTH, protocol)],
            timeout,
        )
        _LOGGER.debug("Relay for %s is %s:%s", protocol, host, port)
        tunnel = await Tunnel.open(
            host, port, self._pk, self._sk, grid=False, tunnel_id=tunnel_id, timeout=timeout
        )
        # The relay picks the endpoint; make sure it is the peer we asked for.
        # OpenSDG does not check this.
        if verify_peer and tunnel.remote_key != peer_id:
            _LOGGER.debug(
                "Peer key mismatch: asked for %s…, got %s…",
                peer_id.hex()[:8],
                tunnel.remote_key.hex()[:8],
            )
            tunnel.close()
            raise ProtocolError("Peer key does not match the requested peer ID")
        return tunnel

    async def pair_remote(self, otp: str, timeout: float = 60) -> bytes:
        """Pair with the phone that generated the OTP; returns the phone's peer ID."""
        digits = "".join(c for c in otp if c.isdigit())
        if not MIN_OTP_LENGTH <= len(digits) < 32:
            raise ValueError("OTP has the wrong length")

        # Only part of the OTP goes to the server; the rest is proven in the
        # challenge-response below.
        host, port, tunnel_id = await self._request(
            MSG_PAIR_REMOTE, [(2, proto.LENGTH, digits[:-3])], DEFAULT_TIMEOUT
        )
        _LOGGER.debug("Relay for pairing is %s:%s", host, port)
        tunnel = await Tunnel.open(
            host, port, self._pk, self._sk, grid=False, tunnel_id=tunnel_id
        )
        paired = False
        try:
            # The iOS app calls us right after the pairing result, and the
            # grid only lets the call through if the phone is on our list of
            # pairings. So register it now, before the challenge.
            self._start_accepting_calls()
            await self.register_pairings([tunnel.remote_key])
            _LOGGER.debug("Registered the phone with the grid")
            async with asyncio.timeout(timeout):
                expected: bytes | None = None
                while True:
                    data = await tunnel.recv()
                    if not data:
                        continue
                    if data[0] == MSG_PAIRING_CHALLENGE:
                        response, expected = pairing_response(
                            digits, self._pk, tunnel.remote_key, tunnel.session_key, data
                        )
                        await tunnel.send(response)
                    elif data[0] == MSG_PAIRING_RESULT:
                        if expected is None or data[1:33] != expected:
                            raise PairingFailed("Pairing verification failed")
                        paired = True
                        return tunnel.remote_key
        finally:
            tunnel.close()
            if not paired:
                await self._stop_accepting_calls()

    async def fetch_house_config(
        self, phone_id: bytes, user_name: str, timeout: float | None = None
    ) -> dict[str, Any]:
        """Get the house configuration from the phone we just paired with.

        The Android app waits for us to call it, while the iOS app calls us
        (issue #2). Both ways run at once and the first to deliver the house
        wins. If both fail, the error of our own call is raised.
        """
        if timeout is None:
            timeout = CONFIG_TIMEOUT
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        self.config_errors = []
        if self._calls is None:
            self._start_accepting_calls()
        ours = loop.create_task(self._fetch_by_calling(phone_id, user_name, deadline))
        theirs = loop.create_task(
            self._fetch_from_app_call(
                phone_id, user_name, min(deadline, loop.time() + INCOMING_CALL_TIMEOUT)
            )
        )
        pending = {ours, theirs}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        _LOGGER.debug(
                            "House received over %s",
                            "our call" if task is ours else "the app's call",
                        )
                        return task.result()
            if isinstance(theirs.exception(), TimeoutError):
                self.config_errors.append("The app did not call back")
            raise ours.exception()  # type: ignore[misc]
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self._stop_accepting_calls()

    async def _fetch_from_app_call(
        self, phone_id: bytes, user_name: str, deadline: float
    ) -> dict[str, Any]:
        """Wait for the app to call us on the configuration protocol, then ask it."""
        loop = asyncio.get_running_loop()
        expected = phone_id.hex()
        while True:
            calls = self._calls
            if calls is None:
                raise SDGError("Not accepting calls")
            async with asyncio.timeout_at(deadline):
                call = await calls.get()
            from_phone = call.protocol == PROTOCOL_CONFIGURATION and call.peer_id == expected
            await self._reply_to_call(call, accept=from_phone)
            if not from_phone:
                continue
            _LOGGER.debug("Relay for the app's call is %s:%s", call.host, call.port)
            tunnel = await Tunnel.accept(
                call.host,
                call.port,
                self._pk,
                self._sk,
                call.tunnel_id,
                timeout=max(1.0, min(DEFAULT_TIMEOUT, deadline - loop.time())),
            )
            try:
                if tunnel.remote_key != phone_id:
                    raise ProtocolError("The call did not come from the paired phone")
                async with asyncio.timeout_at(max(deadline, loop.time() + DEFAULT_TIMEOUT)):
                    return await self._request_house(tunnel, user_name)
            finally:
                tunnel.close()

    async def _fetch_by_calling(
        self, phone_id: bytes, user_name: str, deadline: float
    ) -> dict[str, Any]:
        """Call the phone and ask it for the house, retrying when it can't be reached."""
        attempts = len(CONFIG_RETRY_DELAYS) + 1
        last_err: SDGError | None = None
        for attempt in range(1, attempts + 1):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            _LOGGER.debug("Fetching house configuration, attempt %d of %d", attempt, attempts)
            self._config_request_sent = False
            try:
                async with asyncio.timeout(remaining):
                    return await self._fetch_house_config_once(phone_id, user_name)
            except (ConnectionRefused, ConnectionClosed) as err:
                last_err = err
                self.config_errors.append(str(err))
                _LOGGER.debug("Attempt %d failed: %s", attempt, err)
            except TimeoutError:
                if self._config_request_sent:
                    # The app got the request and stayed silent (issue #2)
                    self.config_errors.append("No answer from the app")
                    _LOGGER.debug("Attempt %d failed: no answer from the app", attempt)
                    raise PeerSilent("The app did not answer the request") from None
                if last_err is not None:
                    raise last_err from None
                raise
            if attempt < attempts:
                delay = CONFIG_RETRY_DELAYS[attempt - 1]
                if asyncio.get_running_loop().time() + delay >= deadline:
                    break
                await asyncio.sleep(delay)
        if last_err is None:
            raise TimeoutError("Timed out fetching the house configuration")
        raise last_err

    async def _fetch_house_config_once(
        self, phone_id: bytes, user_name: str
    ) -> dict[str, Any]:
        """One attempt at calling the phone and asking for the house."""
        # The phone does not present the key it paired with on this tunnel
        # (issue #1), so it cannot be checked like a thermostat. The pairing
        # itself was verified with the OTP.
        tunnel = await self.connect_to_peer(
            phone_id, PROTOCOL_CONFIGURATION, verify_peer=False
        )
        try:
            return await self._request_house(tunnel, user_name, outgoing=True)
        finally:
            tunnel.close()

    async def _request_house(
        self, tunnel: Tunnel, user_name: str, outgoing: bool = False
    ) -> dict[str, Any]:
        """Send the configuration request on a tunnel to the phone and read the house."""
        request = {
            "phoneName": user_name,
            "phonePublicKey": self._pk.hex(),
            "chunkedMessage": True,
        }
        # Compact, like OpenSDG sends it
        payload = json.dumps(request, separators=(",", ":")).encode()
        _LOGGER.debug(
            "Requesting house configuration (%d bytes, fields %s)",
            len(payload),
            sorted(request),
        )
        await tunnel.send(payload)
        if outgoing:
            self._config_request_sent = True

        data = b""
        try:
            data = await tunnel.recv()
            _LOGGER.debug("Received %d bytes from the app", len(data))
            total = len(data)
            # Chunked mode: first packet starts with int 0 and the total
            # length (little-endian), so it cannot be mistaken for JSON.
            if len(data) > 8 and data[:4] == bytes(4):
                total = int.from_bytes(data[4:8], "little")
                data = data[8:]
                _LOGGER.debug("House configuration is %d bytes, chunked", total)
            while len(data) < total:
                chunk = await tunnel.recv()
                _LOGGER.debug("Received chunk of %d bytes", len(chunk))
                data += chunk
        except ConnectionClosed:
            _LOGGER.debug("The app closed the connection after %d bytes", len(data))
            raise
        return json.loads(data[:total].decode())
