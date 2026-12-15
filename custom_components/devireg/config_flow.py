"""Config flow for DEVIreg Smart."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig

from .api import (
    AppClosedConnection,
    CannotConnect,
    DeviRegError,
    InvalidOtp,
    KeyNotAccepted,
    PairingResult,
    Room,
    check_thermostats,
    pair,
)
from .const import (
    CONF_HOUSE_NAME,
    CONF_NAME,
    CONF_OTP,
    CONF_PEER_ID,
    CONF_PRIVATE_KEY,
    CONF_ROOMS,
    CONF_SCHEDULE_RANGE,
    CONF_USER_NAME,
    DOMAIN,
)
from .sdg import generate_private_key, public_key

_LOGGER = logging.getLogger(__name__)

CONF_CONFIG = "config"

STEP_PAIR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_OTP): str,
        vol.Optional(CONF_USER_NAME, default="Home Assistant"): str,
    }
)

STEP_IMPORT_SCHEMA = vol.Schema(
    {vol.Required(CONF_CONFIG): TextSelector(TextSelectorConfig(multiline=True))}
)

_HEX_KEY = re.compile(r"^[0-9a-fA-F]{64}$")


def parse_devi_config(text: str) -> PairingResult:
    """Read a devi_config.json from ha-devi-mqtt (or the same fields by hand).

    Needs "privateKey" and "rooms", each room with "devicePeerID" (or
    "peerId") and "name" (or "roomName"). Raises ValueError if anything is
    missing or malformed.
    """
    try:
        data = json.loads(text)
    except ValueError as err:
        raise ValueError("not valid JSON") from err
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    key = str(data.get("privateKey") or "").strip()
    if not _HEX_KEY.match(key):
        raise ValueError("privateKey must be 64 hex characters")
    rooms = []
    for index, room in enumerate(data.get("rooms") or []):
        if not isinstance(room, dict):
            raise ValueError("rooms must be a list of objects")
        peer_id = str(room.get("devicePeerID") or room.get("peerId") or "").strip()
        if not _HEX_KEY.match(peer_id):
            raise ValueError(f"room {index + 1} has no valid devicePeerID")
        name = room.get("name") or room.get("roomName") or f"Thermostat {index + 1}"
        rooms.append(Room(peer_id=peer_id.lower(), name=str(name)))
    if not rooms:
        raise ValueError("no rooms")
    return PairingResult(
        private_key=key.lower(),
        house_name=str(data.get("houseName") or "DEVIreg"),
        rooms=rooms,
    )


class DeviRegConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair Home Assistant with a house shared from the DEVIsmart app."""

    VERSION = 1

    def __init__(self) -> None:
        # One key for every attempt in this flow, so the app sees the same
        # client when the user tries again with a fresh code
        self._private_key = generate_private_key()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> DeviRegOptionsFlow:
        return DeviRegOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["pair", "import_config"])

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                result = await pair(
                    user_input[CONF_OTP],
                    user_input[CONF_USER_NAME],
                    private_key=self._private_key,
                )
            except InvalidOtp:
                errors["base"] = "invalid_otp"
            except AppClosedConnection as err:
                _LOGGER.warning("Pairing failed: %s (%s)", err, err.__cause__)
                errors["base"] = "app_refused"
            except CannotConnect as err:
                _LOGGER.warning("Pairing failed: %s", err)
                errors["base"] = "cannot_connect"
            except DeviRegError:
                errors["base"] = "no_thermostats"
            except Exception:
                _LOGGER.exception("Unexpected error while pairing")
                errors["base"] = "unknown"
            else:
                return await self._create_house(result)

        return self.async_show_form(
            step_id="pair", data_schema=STEP_PAIR_SCHEMA, errors=errors
        )

    async def async_step_import_config(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a house from a key and thermostat IDs another tool already paired."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                result = parse_devi_config(user_input[CONF_CONFIG])
            except ValueError as err:
                _LOGGER.warning("Could not import the configuration: %s", err)
                errors["base"] = "invalid_config"
            else:
                try:
                    await check_thermostats(result.private_key, result.rooms)
                except KeyNotAccepted:
                    errors["base"] = "key_not_accepted"
                except CannotConnect as err:
                    _LOGGER.warning("Import failed: %s", err)
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected error while importing")
                    errors["base"] = "unknown"
                else:
                    return await self._create_house(result)

        return self.async_show_form(
            step_id="import_config", data_schema=STEP_IMPORT_SCHEMA, errors=errors
        )

    async def _create_house(self, result: PairingResult) -> ConfigFlowResult:
        configured = {
            room[CONF_PEER_ID]
            for entry in self._async_current_entries()
            for room in entry.data.get(CONF_ROOMS, [])
        }
        if any(room.peer_id in configured for room in result.rooms):
            return self.async_abort(reason="already_configured")

        # The key identifies the entry: each pairing makes a new one
        our_id = public_key(bytes.fromhex(result.private_key)).hex()
        await self.async_set_unique_id(our_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=result.house_name,
            data={
                CONF_PRIVATE_KEY: result.private_key,
                CONF_HOUSE_NAME: result.house_name,
                CONF_ROOMS: [
                    {CONF_PEER_ID: room.peer_id, CONF_NAME: room.name}
                    for room in result.rooms
                ],
            },
        )


class DeviRegOptionsFlow(OptionsFlow):
    """Options for a house."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCHEDULE_RANGE, False)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {vol.Optional(CONF_SCHEDULE_RANGE, default=current): bool}
            ),
        )
