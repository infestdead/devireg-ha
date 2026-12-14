"""Tests for the SDG and dominion protocol layers."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from nacl.bindings import crypto_secretbox

from custom_components.devireg import dominion
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import Grid, ProtocolError, generate_private_key, proto
from custom_components.devireg.sdg import grid as grid_module
from custom_components.devireg.sdg.crypto import xsalsa20_xor

from .fake_sdg import FakeGrid, FakeIPhone, FakePhone, FakeThermostat


def test_xsalsa20_matches_libsodium() -> None:
    # secretbox = Poly1305 tag + (message XOR keystream[32:]), so prefixing
    # 32 zero bytes exposes keystream bytes 32..63 from libsodium.
    key, nonce = os.urandom(32), os.urandom(24)
    expected = crypto_secretbox(bytes(64), nonce, key)[16:]
    ours = xsalsa20_xor(bytes(96), nonce, key)[32:]
    assert ours == expected


def test_proto_roundtrip() -> None:
    data = proto.encode(
        [
            (1, proto.FIXED32, 0xF09D8C95),
            (2, proto.VARINT, 300),
            (4, proto.LENGTH, b"\x00\x01"),
            (5, proto.LENGTH, "Mdg-NaCl/binary"),
        ]
    )
    assert proto.decode(data) == {1: 0xF09D8C95, 2: 300, 4: b"\x00\x01", 5: b"Mdg-NaCl/binary"}


def _packet(code: int, payload: bytes) -> bytes:
    # Incoming packets have no prefix byte
    msg_class = dominion.CODE_INFO.get(code, (dominion.MsgClass.DOMINION_SCHEDULER,))[0]
    return bytes([msg_class]) + code.to_bytes(2, "little") + bytes([len(payload)]) + payload


def test_dominion_parsing() -> None:
    data = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_HEATING_INFO, b"\x01")
        + _packet(Code.SYSTEM_ROOM_NAME, b"\x07Kitchen" + bytes(25))
    )
    packets = list(dominion.iter_packets(data + b"\x06\x00"))  # truncated tail dropped
    assert [code for _, code, _ in packets] == [
        Code.HEATING_TEMPERATURE_ROOM,
        Code.SYSTEM_HEATING_INFO,
        Code.SYSTEM_ROOM_NAME,
    ]
    assert dominion.decode_value(dominion.DECIMAL, packets[0][2]) == 21.5
    assert dominion.decode_value(dominion.STRING, packets[2][2]) == "Kitchen"


def test_dominion_requests() -> None:
    assert dominion.read_request(Code.HEATING_TEMPERATURE_FLOOR) == bytes([1, 6, 0x72, 0x72, 0])
    assert dominion.write_decimal(Code.SCHEDULER_SETPOINT_MANUAL, 21.5) == bytes(
        [0, 7, 0x94, 0x72, 2]
    ) + (2150).to_bytes(2, "little")


async def test_house_end_to_end(socket_enabled) -> None:
    initial = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.HEATING_TEMPERATURE_FLOOR, (2300).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME]))
        + _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2200).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_HEATING_INFO, b"\x01")
        # Real thermostats also report codes we only write (seen on hardware)
        + _packet(Code.SCHEDULER_AWAY, bytes(14))
        + _packet(0x1234, b"\x00")
    )
    thermostat = FakeThermostat(initial)
    grid = FakeGrid(thermostat)
    servers = await grid.start()

    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], servers
    )
    updated = asyncio.Event()
    house.add_listener(lambda t: updated.set() if t.values else None)
    try:
        await house.start()
        await asyncio.wait_for(updated.wait(), 5)

        t = house.thermostats[thermostat.peer_id]
        assert t.connected
        assert t.get(Code.HEATING_TEMPERATURE_ROOM) == 21.5
        assert t.get(Code.HEATING_TEMPERATURE_FLOOR) == 23.0
        assert t.mode == "schedule"
        assert t.target_temperature == 22.0
        assert grid.calls[0][3] == b"dominion-1.0"
        assert grid.pings >= 1

        await t.set_target_temperature(24)
        await asyncio.wait_for(thermostat.got_data.wait(), 5)
        assert thermostat.received[0] == dominion.write_decimal(
            Code.SCHEDULER_SETPOINT_TEMPORARY, 24
        ) + dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, 6)
    finally:
        await house.stop()
        await grid.stop()


async def test_connect_to_peer_rejects_wrong_key(socket_enabled) -> None:
    """A relay that hands us a different endpoint than the peer we asked for is refused."""
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    client = Grid(generate_private_key(), servers)
    try:
        await client.connect()
        with pytest.raises(ProtocolError):
            await client.connect_to_peer(bytes(32), "dominion-1.0")
        tunnel = await client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0")
        tunnel.close()
        # The phone's configuration tunnel is opened without the check (issue #1)
        tunnel = await client.connect_to_peer(bytes(32), "dominion-1.0", verify_peer=False)
        tunnel.close()
    finally:
        await client.close()
        await grid.stop()


HOUSE = {"houseName": "Flat", "rooms": [{"peerId": "AB" * 32, "roomName": "Bath"}]}


def _fake_pairing(
    monkeypatch, phone: FakePhone, register: bool = True, incoming_timeout: float = 0.3
) -> None:
    """Skip the OTP step and the waits between config attempts."""

    async def paired(self, otp, timeout=60):
        # What pair_remote does around the OTP exchange
        phone_id = bytes.fromhex(phone.peer_id)
        if register:
            self._start_accepting_calls()
            await self.register_pairings([phone_id])
        return phone_id

    monkeypatch.setattr(Grid, "pair_remote", paired)
    monkeypatch.setattr(grid_module, "CONFIG_RETRY_DELAYS", (0, 0, 0, 0))
    monkeypatch.setattr(grid_module, "INCOMING_CALL_TIMEOUT", incoming_timeout)


async def test_pair_retries_when_the_app_hangs_up(socket_enabled, monkeypatch) -> None:
    """The app hanging up on the first requests is retried with the same key."""
    from custom_components.devireg.api import pair

    phone = FakePhone(HOUSE, hang_ups=2)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    key = generate_private_key()
    try:
        result = await pair("123-456-789", "HA", servers, private_key=key)
        assert result.house_name == "Flat"
        assert [room.peer_id for room in result.rooms] == ["ab" * 32]
        assert result.private_key == key.hex()
        assert len(phone.received) == 3
    finally:
        await grid.stop()


async def test_pair_retries_when_the_relay_refuses(socket_enabled, monkeypatch) -> None:
    """A refused CALL_REMOTE right after pairing is retried."""
    from custom_components.devireg.api import pair

    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    grid.refuse_calls = 3
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert len(grid.calls) == 4
        assert len(phone.received) == 1
    finally:
        await grid.stop()


async def test_pair_gives_up_when_the_relay_always_refuses(socket_enabled, monkeypatch) -> None:
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    grid.refuse_calls = 100
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        # The app stopped listening, which is reported like the app hanging up
        with pytest.raises(AppClosedConnection) as err:
            await pair("123-456-789", "HA", servers)
        assert "refused" in str(err.value)
        assert len(grid.calls) == len(grid_module.CONFIG_RETRY_DELAYS) + 1
    finally:
        await grid.stop()


async def test_unexpected_call_is_refused(socket_enabled, monkeypatch, caplog) -> None:
    """While pairing, a call that isn't the phone on the configuration protocol is refused."""
    import logging

    from custom_components.devireg.api import AppClosedConnection, pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakePhone()
    grid = FakeGrid(phone)
    grid.call_back_protocol = "dominion-1.0"
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert grid.call_replies and all(reply[2] == 0 for reply in grid.call_replies)
        assert "Incoming call from " + phone.peer_id[:8] in caplog.text
        summary = [r.getMessage() for r in caplog.records if "Fetching the house failed" in r.getMessage()]
        assert len(summary) == 1
        assert "Peer closed the connection" in summary[0]
        assert f"{phone.peer_id[:8]}… (dominion-1.0)" in summary[0]
    finally:
        await grid.stop()


async def test_iphone_pairs_by_calling_us(socket_enabled, monkeypatch, caplog) -> None:
    """The iOS app hangs up on our call and calls us instead; we accept and get the house."""
    import logging

    from custom_components.devireg.api import pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakeIPhone(HOUSE)
    grid = FakeGrid(phone)
    grid.stranger_calls_first = True
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert [room.peer_id for room in result.rooms] == ["ab" * 32]
        assert phone.redy == b"\x00"
        assert grid.pairings == [[bytes.fromhex(phone.peer_id)]]
        # The stranger was refused, the phone accepted
        assert [(reply[1], reply[2]) for reply in grid.call_replies] == [(8, 0), (9, 1)]
        request = json.loads(phone.received[-1])
        assert request["phoneName"] == "HA"
        assert "House received over the app's call" in caplog.text
    finally:
        await grid.stop()


async def test_iphone_without_registration_fails(socket_enabled, monkeypatch) -> None:
    """Without registering the phone, the grid never passes its call on: today's failure."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakeIPhone(HOUSE)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, register=False)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert grid.pairings == []
        assert phone.redy is None
    finally:
        await grid.stop()


async def test_android_still_pairs_over_our_call(socket_enabled, monkeypatch, caplog) -> None:
    import logging

    from custom_components.devireg.api import pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert "House received over our call" in caplog.text
    finally:
        await grid.stop()


def test_accepted_tunnel_rejects_replayed_nonces() -> None:
    """On a call we accept, the caller's nonces must strictly increase."""
    from custom_components.devireg.sdg.tunnel import Tunnel

    tunnel = Tunnel(None, None, bytes(32), bytes(32), grid=False)
    tunnel._accept_peer_nonce((1).to_bytes(8, "big"))
    tunnel._accept_peer_nonce((2).to_bytes(8, "big"))
    for nonce in (2, 1):
        with pytest.raises(ProtocolError):
            tunnel._accept_peer_nonce(nonce.to_bytes(8, "big"))


async def test_check_thermostats(socket_enabled) -> None:
    """An imported key is checked against the thermostats before it is saved."""
    from custom_components.devireg.api import KeyNotAccepted, check_thermostats

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    key = generate_private_key().hex()
    try:
        good = Room(thermostat.peer_id, "Bath")
        bad = Room("00" * 32, "Gone")
        assert await check_thermostats(key, [good, bad], servers, timeout=5) == 1
        with pytest.raises(KeyNotAccepted):
            await check_thermostats(key, [bad], servers, timeout=5)
    finally:
        await grid.stop()


async def test_pair_reports_a_silent_app(socket_enabled, monkeypatch, caplog) -> None:
    """The app taking the request and never answering is app_refused, not cannot_connect."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone(silent=True)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    monkeypatch.setattr(grid_module, "CONFIG_TIMEOUT", 0.5)
    try:
        with pytest.raises(AppClosedConnection) as err:
            await pair("123-456-789", "HA", servers)
        assert "did not answer" in str(err.value)
        assert len(phone.received) == 1
        summary = [r.getMessage() for r in caplog.records if "Fetching the house failed" in r.getMessage()]
        assert summary == [
            "Fetching the house failed. Attempts: No answer from the app; The app did not call back."
            " Calls from the app: none"
        ]
    finally:
        await grid.stop()


async def test_pair_reports_app_closing_the_connection(socket_enabled, monkeypatch) -> None:
    """The app hanging up instead of sending the house is a clear pairing error."""
    import json

    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone()
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        # Tried every time, then gave up
        assert len(phone.received) == len(grid_module.CONFIG_RETRY_DELAYS) + 1
        request = json.loads(phone.received[0])
        assert request["phoneName"] == "HA"
        assert request["chunkedMessage"] is True
    finally:
        await grid.stop()


def _addrinfo(*ips):
    import socket

    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]


async def test_resolve_servers(monkeypatch) -> None:
    """Grid servers come from DNS, deduplicated, on port 443."""
    loop = asyncio.get_running_loop()

    async def lookup(host, port, **kwargs):
        assert host == grid_module.GRID_HOSTNAME
        return _addrinfo("192.0.2.1", "192.0.2.2", "192.0.2.1")

    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    assert await grid_module.resolve_servers() == [("192.0.2.1", 443), ("192.0.2.2", 443)]


@pytest.mark.parametrize("answer", [OSError("no such host"), []])
async def test_resolve_servers_fails_clearly(monkeypatch, answer) -> None:
    """No DNS answer is a clear error, which pairing reports as cannot_connect."""
    from custom_components.devireg.api import CannotConnect, pair
    from custom_components.devireg.sdg import SDGError

    loop = asyncio.get_running_loop()

    async def lookup(host, port, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    with pytest.raises(SDGError, match="Could not look up the Danfoss grid servers"):
        await grid_module.resolve_servers()
    with pytest.raises(CannotConnect, match="Could not look up"):
        await pair("123-456-789", "HA")


async def test_grid_skips_a_dead_server(socket_enabled, monkeypatch) -> None:
    """A server that doesn't answer is skipped and the next one is used."""
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    # Accepts TCP but never answers the handshake
    dead = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    dead_server = ("127.0.0.1", dead.sockets[0].getsockname()[1])
    monkeypatch.setattr(grid_module, "SERVER_TIMEOUT", 0.3)
    monkeypatch.setattr(grid_module.random, "shuffle", lambda items: None)
    client = Grid(generate_private_key(), [dead_server, *servers])
    try:
        await client.connect()
        assert client.connected
    finally:
        await client.close()
        dead.close()
        await grid.stop()
