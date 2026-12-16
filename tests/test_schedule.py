"""Tests for the weekly schedule format, sensor and action."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg import dominion, schedule
from custom_components.devireg.const import DOMAIN
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

# What Баня reported: every day 06:00-14:15 and 15:30-23:00, periods 3-5 unused
BANYA_WEEK_1 = bytes.fromhex("86aecf97" * 7)
BANYA_WEEK_2 = bytes(42)


def test_decode_real_schedule() -> None:
    week = schedule.decode_week(BANYA_WEEK_1, BANYA_WEEK_2)
    assert schedule.week_to_attribute(week)["mon"] == [["06:00", "14:15"], ["15:30", "23:00"]]
    assert all(week[day] == week["mon"] for day in schedule.DAYS)


def test_time_byte_encoding() -> None:
    for text, byte in [("06:00", 0x86), ("14:15", 0xAE), ("15:30", 0xCF), ("22:45", 0xF6), ("24:00", 0x98)]:
        minutes = schedule.parse_time(text)
        assert schedule.encode_time(minutes) == byte
        assert schedule.decode_time(byte) == minutes
    # Unused and unknown bytes are skipped, not errors
    assert schedule.decode_time(0) is None
    assert schedule.decode_time(0x06) is None
    assert schedule.decode_time(0x9F) is None


def test_encode_round_trip() -> None:
    assert schedule.encode_week(schedule.decode_week(BANYA_WEEK_1, BANYA_WEEK_2)) == (
        BANYA_WEEK_1,
        BANYA_WEEK_2,
    )
    week = {day: [] for day in schedule.DAYS}
    week["wed"] = [(0, 60), (120, 180), (240, 300), (360, 420), (1380, 1440)]
    week_1, week_2 = schedule.encode_week(week)
    assert len(week_1) == 28 and len(week_2) == 42
    assert schedule.decode_week(week_1, week_2) == week


@pytest.mark.parametrize(
    ("periods", "error"),
    [
        ([("06:00", "06:00")], "not before"),
        ([("06:00", "09:00"), ("08:00", "10:00")], "overlap"),
        ([("06:10", "09:00")], "quarter hour"),
        ([("06:00", "25:00")], "not a valid time"),
        ([(f"0{h}:00", f"0{h}:30") for h in range(6)], "at most 5"),
    ],
)
def test_validation(periods, error) -> None:
    from custom_components.devireg.services import parse_schedule

    with pytest.raises(ValueError, match=error):
        parse_schedule({"mon": [list(p) for p in periods]})


def test_parse_accepts_both_period_shapes() -> None:
    from custom_components.devireg.services import parse_schedule

    days = parse_schedule(
        {"Monday": [["17:00", "22:00"], {"start": "06:00", "end": "08:30"}], "sun": []}
    )
    assert days == {"mon": [(360, 510), (1020, 1320)], "sun": []}


def test_comfort_and_next_change() -> None:
    week = schedule.decode_week(BANYA_WEEK_1, BANYA_WEEK_2)
    monday = datetime(2026, 12, 14, 10, 0)
    assert schedule.in_comfort(week, monday)
    assert schedule.next_change(week, monday) == datetime(2026, 12, 14, 14, 15)
    late = datetime(2026, 12, 14, 23, 30)
    assert not schedule.in_comfort(week, late)
    assert schedule.next_change(week, late) == datetime(2026, 12, 15, 6, 0)
    assert schedule.next_change({day: [] for day in schedule.DAYS}, monday) is None


async def _setup(hass: HomeAssistant, with_schedule: bool = True):
    initial = (
        _packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME]))
        + _packet(Code.SYSTEM_ROOM_NAME, bytes([8]) + b"Bathroom")
    )
    if with_schedule:
        initial += _packet(Code.SCHEDULER_WEEK, bytes([28]) + BANYA_WEEK_1)
        initial += _packet(Code.SCHEDULER_WEEK_2, bytes([42]) + BANYA_WEEK_2)
    thermostat = FakeThermostat(initial)
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "private_key": generate_private_key().hex(),
            "house_name": "My Flat",
            "rooms": [{"peer_id": thermostat.peer_id, "name": "Bathroom"}],
        },
    )
    entry.add_to_hass(hass)
    patcher = patch("custom_components.devireg.sdg.grid.resolve_servers", return_value=servers)
    patcher.start()
    assert await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(50):
        await hass.async_block_till_done()
        state = hass.states.get("climate.bathroom")
        if state and state.state != "unavailable":
            break
        await asyncio.sleep(0.1)

    async def stop() -> None:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        patcher.stop()
        await grid.stop()

    return thermostat, stop


async def test_schedule_sensor(hass: HomeAssistant, socket_enabled) -> None:
    _, stop = await _setup(hass)
    try:
        state = hass.states.get("sensor.bathroom_schedule")
        assert state.state in ("comfort", "economy")
        assert state.attributes["schedule"]["sun"] == [["06:00", "14:15"], ["15:30", "23:00"]]
        assert state.attributes["next_change"]
    finally:
        await stop()


async def test_schedule_sensor_unavailable_until_received(hass: HomeAssistant, socket_enabled) -> None:
    _, stop = await _setup(hass, with_schedule=False)
    try:
        assert hass.states.get("sensor.bathroom_schedule").state == "unavailable"
    finally:
        await stop()


async def test_set_schedule_writes_both_arrays(hass: HomeAssistant, socket_enabled) -> None:
    thermostat, stop = await _setup(hass)
    try:
        await hass.services.async_call(
            DOMAIN,
            "set_schedule",
            {
                "entity_id": "sensor.bathroom_schedule",
                "schedule": {"mon": [["06:00", "08:30"], ["17:00", "22:00"]], "sat": []},
            },
            blocking=True,
        )
        await asyncio.wait_for(thermostat.got_data.wait(), 5)
        expected = schedule.decode_week(BANYA_WEEK_1, BANYA_WEEK_2)
        expected["mon"] = [(360, 510), (1020, 1320)]
        expected["sat"] = []
        week_1, week_2 = schedule.encode_week(expected)
        # Days left out are unchanged; both arrays go in one message
        assert thermostat.received[0] == dominion.write_array(
            Code.SCHEDULER_WEEK, week_1
        ) + dominion.write_array(Code.SCHEDULER_WEEK_2, week_2)

        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "set_schedule",
                {"entity_id": "climate.bathroom", "schedule": {"mon": [["09:00", "08:00"]]}},
                blocking=True,
            )
        assert len(thermostat.received) == 1
    finally:
        await stop()


async def test_set_schedule_writes_every_target_and_names_failures(hass: HomeAssistant) -> None:
    """Several targets: each keeps its own other days, and a failure names the thermostat."""
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.devireg.api import DeviRegError
    from custom_components.devireg.services import async_setup_services

    def thermostat(name: str, week) -> MagicMock:
        t = MagicMock()
        t.name = name
        t.schedule = week
        t.set_schedule = AsyncMock()
        return t

    banya = schedule.decode_week(BANYA_WEEK_1, BANYA_WEEK_2)
    other = {day: [(420, 480)] for day in schedule.DAYS}
    first, second = thermostat("Living", banya), thermostat("Kitchen", other)
    async_setup_services(hass)
    with patch("custom_components.devireg.services._thermostats", return_value=[first, second]):
        await hass.services.async_call(
            DOMAIN, "set_schedule",
            {"entity_id": ["sensor.a", "sensor.b"], "schedule": {"mon": [["06:00", "07:00"]]}},
            blocking=True,
        )
        assert first.set_schedule.call_args.args[0]["mon"] == [(360, 420)]
        assert first.set_schedule.call_args.args[0]["tue"] == banya["tue"]
        assert second.set_schedule.call_args.args[0]["mon"] == [(360, 420)]
        assert second.set_schedule.call_args.args[0]["tue"] == [(420, 480)]

        first.set_schedule = AsyncMock(side_effect=DeviRegError("Living is not connected"))
        second.set_schedule = AsyncMock()
        with pytest.raises(HomeAssistantError, match="Living.*other thermostats were updated"):
            await hass.services.async_call(
                DOMAIN, "set_schedule",
                {"entity_id": ["sensor.a", "sensor.b"], "schedule": {"sun": []}},
                blocking=True,
            )
        second.set_schedule.assert_awaited_once()

        # A target without a schedule yet stops everything before any write
        second.schedule = None
        first.set_schedule = AsyncMock()
        with pytest.raises(HomeAssistantError, match="hasn't been received"):
            await hass.services.async_call(
                DOMAIN, "set_schedule",
                {"entity_id": ["sensor.a", "sensor.b"], "schedule": {"sun": []}},
                blocking=True,
            )
        first.set_schedule.assert_not_awaited()
