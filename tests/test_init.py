"""Tests for the config flow and entity setup inside Home Assistant."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg.api import InvalidOtp, PairingResult, Room
from custom_components.devireg.const import DOMAIN
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet


async def _start(hass: HomeAssistant, option: str):
    """Open the config flow and pick an option from the first menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["pair", "import_config"]
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": option}
    )


async def test_config_flow_creates_house(hass: HomeAssistant) -> None:
    result = await _start(hass, "pair")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pair"

    pairing = PairingResult(
        private_key=generate_private_key().hex(),
        house_name="My Flat",
        rooms=[Room("ab" * 32, "Bathroom"), Room("cd" * 32, "Kitchen")],
    )
    with (
        patch("custom_components.devireg.config_flow.pair", return_value=pairing),
        patch("custom_components.devireg.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"otp": "123-456-789", "user_name": "HA"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "My Flat"
    assert [room["name"] for room in result["data"]["rooms"]] == ["Bathroom", "Kitchen"]


async def test_config_flow_bad_otp(hass: HomeAssistant) -> None:
    result = await _start(hass, "pair")
    with patch("custom_components.devireg.config_flow.pair", side_effect=InvalidOtp):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"otp": "1", "user_name": "HA"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_otp"}


async def test_config_flow_app_refused(hass: HomeAssistant) -> None:
    from custom_components.devireg.api import AppClosedConnection

    result = await _start(hass, "pair")
    with patch(
        "custom_components.devireg.config_flow.pair",
        side_effect=AppClosedConnection("closed"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"otp": "123-456-789", "user_name": "HA"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "app_refused"}


async def test_config_flow_reuses_key_across_attempts(hass: HomeAssistant) -> None:
    """Every attempt in one flow pairs with the same key, and the entry keeps it."""
    from custom_components.devireg.api import AppClosedConnection

    result = await _start(hass, "pair")
    keys: list[bytes] = []

    async def fake_pair(otp, user_name, servers=None, private_key=None):
        keys.append(private_key)
        if len(keys) == 1:
            raise AppClosedConnection("closed")
        return PairingResult(
            private_key=private_key.hex(),
            house_name="My Flat",
            rooms=[Room("ab" * 32, "Bathroom")],
        )

    with (
        patch("custom_components.devireg.config_flow.pair", side_effect=fake_pair),
        patch("custom_components.devireg.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"otp": "123-456-789", "user_name": "HA"}
        )
        assert result["errors"] == {"base": "app_refused"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"otp": "987-654-321", "user_name": "HA"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert keys[0] is not None and keys[0] == keys[1]
    assert result["data"]["private_key"] == keys[0].hex()


# As ha-devi-mqtt writes it: Gson, upper-case key, our own peerId at the top
DEVI_CONFIG = """{
  "privateKey": "%s",
  "peerId": "%s",
  "userName": "ha-user",
  "houseName": "My Flat",
  "homePeerId": null,
  "rooms": [
    {"name": "Bathroom", "devicePeerID": "%s", "serialNumber": "123"},
    {"name": "Kitchen", "devicePeerID": "%s", "serialNumber": null}
  ]
}"""


def _devi_config(key: bytes) -> str:
    return DEVI_CONFIG % (key.hex().upper(), "ee" * 32, "AB" * 32, "cd" * 32)


def test_parse_devi_config() -> None:
    from custom_components.devireg.config_flow import parse_devi_config

    key = generate_private_key()
    result = parse_devi_config(_devi_config(key))
    assert result.private_key == key.hex()
    assert result.house_name == "My Flat"
    # Only rooms become thermostats, not the top-level peerId
    assert [(r.peer_id, r.name) for r in result.rooms] == [
        ("ab" * 32, "Bathroom"),
        ("cd" * 32, "Kitchen"),
    ]
    # The same fields as the app sends them are accepted too
    result = parse_devi_config(
        '{"privateKey": "%s", "rooms": [{"roomName": "Hall", "peerId": "%s"}]}'
        % (key.hex(), "12" * 32)
    )
    assert result.house_name == "DEVIreg"
    assert result.rooms[0].name == "Hall"


async def test_config_flow_imports_devi_config(hass: HomeAssistant) -> None:
    key = generate_private_key()
    result = await _start(hass, "import_config")
    assert result["step_id"] == "import_config"
    with (
        patch(
            "custom_components.devireg.config_flow.check_thermostats", return_value=2
        ) as check,
        patch("custom_components.devireg.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"config": _devi_config(key)}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "My Flat"
    assert result["data"]["private_key"] == key.hex()
    assert [room["peer_id"] for room in result["data"]["rooms"]] == ["ab" * 32, "cd" * 32]
    assert check.call_args.args[0] == key.hex()


async def test_config_flow_import_errors(hass: HomeAssistant) -> None:
    from custom_components.devireg.api import KeyNotAccepted

    key = generate_private_key()
    result = await _start(hass, "import_config")
    for text in ("not json", '{"privateKey": "%s", "rooms": []}' % key.hex(), '{"rooms": []}'):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"config": text}
        )
        assert result["errors"] == {"base": "invalid_config"}, text
    with patch(
        "custom_components.devireg.config_flow.check_thermostats",
        side_effect=KeyNotAccepted("no"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"config": _devi_config(key)}
        )
    assert result["errors"] == {"base": "key_not_accepted"}


async def test_config_flow_import_already_configured(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        data={"private_key": "00" * 32, "house_name": "x", "rooms": [{"peer_id": "ab" * 32, "name": "B"}]},
    ).add_to_hass(hass)
    result = await _start(hass, "import_config")
    with patch("custom_components.devireg.config_flow.check_thermostats", return_value=1):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"config": _devi_config(generate_private_key())}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_setup_creates_entities(hass: HomeAssistant, socket_enabled) -> None:
    initial = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.HEATING_TEMPERATURE_FLOOR, (2300).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.MANUAL]))
        + _packet(Code.SCHEDULER_SETPOINT_MANUAL, (2250).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_HEATING_INFO, b"\x01")
        + _packet(Code.SYSTEM_WINDOW_OPEN, b"\x01")
        + _packet(Code.GLOBAL_SOFTWAREREVISION, bytes([0x7F, 0x01]))
        + _packet(Code.GLOBAL_SERIALNUMBER, (10175249).to_bytes(4, "little"))
        + _packet(Code.SYSTEM_HOUSE_NAME, bytes([7]) + b"My Flat")
        + _packet(Code.SYSTEM_ROOM_NAME, bytes([8]) + b"Bathroom")
        # Installer setup with a 375 W heater (15 x 25 W), 10 h heater on-time
        + _packet(Code.SYSTEM_WIZARD_INFO, bytes([6, 1, 1, 0, 0, 15, 1]))
        + _packet(Code.SYSTEM_RUNTIME_INFO_RELAY_ON_TIME, (36000).to_bytes(4, "little"))
    )
    thermostat = FakeThermostat(initial)
    grid = FakeGrid(thermostat)
    servers = await grid.start()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="My Flat",
        data={
            "private_key": generate_private_key().hex(),
            "house_name": "My Flat",
            "rooms": [{"peer_id": thermostat.peer_id, "name": "Bathroom"}],
        },
    )
    entry.add_to_hass(hass)
    with patch("custom_components.devireg.sdg.grid.resolve_servers", return_value=servers):
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(50):
            await hass.async_block_till_done()
            state = hass.states.get("climate.bathroom")
            if state and state.state != "unavailable":
                break
            await asyncio.sleep(0.1)

        state = hass.states.get("climate.bathroom")
        assert state.state == "heat"
        # Wizard says floor regulation, so the floor reading is the current temperature
        assert state.attributes["current_temperature"] == 23.0
        assert state.attributes["temperature"] == 22.5
        assert state.attributes["hvac_action"] == "heating"
        assert hass.states.get("sensor.bathroom_floor_temperature").state == "23.0"
        assert hass.states.get("binary_sensor.bathroom_heating").state == STATE_ON
        assert hass.states.get("sensor.bathroom_heater_power").state == "375"
        assert float(hass.states.get("sensor.bathroom_energy_total").state) == 3.75
        assert hass.states.get("switch.bathroom_open_window_detection").state == STATE_ON

        from homeassistant.helpers import device_registry as dr

        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, thermostat.peer_id)})
        assert device.sw_version == "1.127"
        assert device.serial_number == "10175249"

        from custom_components.devireg.diagnostics import async_get_config_entry_diagnostics

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        thermostat_diag = diagnostics["thermostats"][0]
        assert thermostat_diag["connected"] is True
        assert thermostat_diag["name"] == "**REDACTED**"
        assert thermostat_diag["values"]["GLOBAL_SERIALNUMBER"] == "**REDACTED**"
        assert "10175249" not in str(diagnostics)
        assert "Bathroom" not in str(diagnostics)
        assert "My Flat" not in str(diagnostics)
        assert entry.data["private_key"] not in str(diagnostics)

        await hass.services.async_call(
            "climate", "set_temperature",
            {"entity_id": "climate.bathroom", "temperature": 23},
            blocking=True,
        )
        await asyncio.wait_for(thermostat.got_data.wait(), 5)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    await grid.stop()

    from custom_components.devireg import dominion

    assert thermostat.received[0] == dominion.write_decimal(Code.SCHEDULER_SETPOINT_MANUAL, 23)


async def _start_thermostat(hass: HomeAssistant, state: ControlState, options: dict):
    """Set up one fake thermostat in the given state; returns (entry, thermostat, grid)."""
    initial = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_CONTROL_INFO, bytes([state]))
        + _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2200).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_SETPOINT_ECONOMY, (1800).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_SETPOINT_MANUAL, (2250).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_ROOM_NAME, bytes([8]) + b"Bathroom")
    )
    thermostat = FakeThermostat(initial)
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="My Flat",
        data={
            "private_key": generate_private_key().hex(),
            "house_name": "My Flat",
            "rooms": [{"peer_id": thermostat.peer_id, "name": "Bathroom"}],
        },
        options=options,
    )
    entry.add_to_hass(hass)
    patcher = patch("custom_components.devireg.sdg.grid.resolve_servers", return_value=servers)
    patcher.start()
    assert await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(50):
        await hass.async_block_till_done()
        state_obj = hass.states.get("climate.bathroom")
        if state_obj and state_obj.state != "unavailable" and state_obj.attributes.get("preset_mode"):
            break
        await asyncio.sleep(0.1)

    async def stop() -> None:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        patcher.stop()
        await grid.stop()

    return entry, thermostat, stop


async def test_schedule_range_off_keeps_one_temperature(hass: HomeAssistant, socket_enabled) -> None:
    from homeassistant.components.climate import ClimateEntityFeature

    _, _, stop = await _start_thermostat(hass, ControlState.AT_HOME, {})
    try:
        state = hass.states.get("climate.bathroom")
        assert state.state == "auto"
        assert state.attributes["temperature"] == 22.0  # comfort, the active setpoint
        assert "target_temp_high" not in state.attributes or state.attributes["target_temp_high"] is None
        features = state.attributes["supported_features"]
        assert features & ClimateEntityFeature.TARGET_TEMPERATURE
        assert not features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    finally:
        await stop()


async def test_schedule_range_on_in_schedule_mode(hass: HomeAssistant, socket_enabled) -> None:
    import pytest
    from homeassistant.components.climate import ClimateEntityFeature
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.devireg import dominion

    _, thermostat, stop = await _start_thermostat(hass, ControlState.AT_HOME, {"schedule_range": True})
    try:
        state = hass.states.get("climate.bathroom")
        assert state.attributes["target_temp_high"] == 22.0
        assert state.attributes["target_temp_low"] == 18.0
        assert state.attributes.get("temperature") is None
        features = state.attributes["supported_features"]
        assert features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        assert not features & ClimateEntityFeature.TARGET_TEMPERATURE

        await hass.services.async_call(
            "climate", "set_temperature",
            {"entity_id": "climate.bathroom", "target_temp_high": 23, "target_temp_low": 17.5},
            blocking=True,
        )
        for _ in range(50):
            if len(thermostat.received) >= 2:
                break
            await asyncio.sleep(0.05)
        assert thermostat.received[:2] == [
            dominion.write_decimal(Code.SCHEDULER_SETPOINT_COMFORT, 23),
            dominion.write_decimal(Code.SCHEDULER_SETPOINT_ECONOMY, 17.5),
        ]

        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": "climate.bathroom", "target_temp_high": 18, "target_temp_low": 21},
                blocking=True,
            )
        assert len(thermostat.received) == 2
    finally:
        await stop()


async def test_schedule_range_on_in_manual_mode(hass: HomeAssistant, socket_enabled) -> None:
    from homeassistant.components.climate import ClimateEntityFeature

    _, _, stop = await _start_thermostat(hass, ControlState.MANUAL, {"schedule_range": True})
    try:
        state = hass.states.get("climate.bathroom")
        assert state.state == "heat"
        assert state.attributes["temperature"] == 22.5
        assert state.attributes.get("target_temp_high") is None
        features = state.attributes["supported_features"]
        assert features & ClimateEntityFeature.TARGET_TEMPERATURE
        assert not features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    finally:
        await stop()


async def test_options_flow_sets_schedule_range(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"private_key": "00" * 32, "house_name": "x", "rooms": []})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.devireg.async_setup_entry", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"schedule_range": True}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"schedule_range": True}
