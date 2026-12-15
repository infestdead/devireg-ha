"""The DEVIreg Smart integration."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .api import CannotConnect, DeviRegHouse, Room
from .const import CONF_NAME, CONF_PEER_ID, CONF_PRIVATE_KEY, CONF_ROOMS, DOMAIN
from .coordinator import DeviRegCoordinator
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# The schedule card, served by the integration so one install brings it
CARD_URL = "/devireg/devireg-schedule-card.js"
CARD_PATH = Path(__file__).parent / "frontend" / "devireg-schedule-card.js"

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

type DeviRegConfigEntry = ConfigEntry[DeviRegCoordinator]


def _card_hash() -> str:
    return sha256(CARD_PATH.read_bytes()).hexdigest()[:12]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions and the schedule card."""
    async_setup_services(hass)
    if hass.http is not None:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
        )
        if "frontend" in hass.config.components:
            from homeassistant.components.frontend import add_extra_js_url

            # A hash of the file, so browsers fetch the card again whenever it changes
            digest = await hass.async_add_executor_job(_card_hash)
            add_extra_js_url(hass, f"{CARD_URL}?v={digest}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DeviRegConfigEntry) -> bool:
    """Set up a DEVIreg Smart house from a config entry."""
    rooms = [Room(room[CONF_PEER_ID], room[CONF_NAME]) for room in entry.data[CONF_ROOMS]]
    house = DeviRegHouse(entry.data[CONF_PRIVATE_KEY], rooms)
    coordinator = DeviRegCoordinator(hass, entry, house)
    try:
        await coordinator.async_start()
    except CannotConnect as err:
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_stop)

    async def _on_stop(_event: Event) -> None:
        await coordinator.async_stop()

    # Entries are not unloaded on shutdown, so close connections explicitly
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop))
    # Changing an option (like the schedule range) reloads the entry
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_reload(hass: HomeAssistant, entry: DeviRegConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: DeviRegConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
