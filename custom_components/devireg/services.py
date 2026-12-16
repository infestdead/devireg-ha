"""Actions of the DEVIreg Smart integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er

from . import schedule
from .api import DeviRegError, Thermostat
from .sdg import SDGError
from .const import DOMAIN

SERVICE_SET_SCHEDULE = "set_schedule"
ATTR_SCHEDULE = "schedule"

_FULL = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_NAMES = {**{day: day for day in schedule.DAYS}, **dict(zip(_FULL, schedule.DAYS))}

SET_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_ids,
        vol.Required(ATTR_SCHEDULE): dict,
    }
)


def _parse_periods(day: str, value: Any) -> list[tuple[int, int]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{day}: expected a list of periods")
    periods = []
    for item in value:
        if isinstance(item, dict):
            start, end = item.get("start"), item.get("end")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item
        else:
            raise ValueError(f"{day}: a period is [start, end] or {{start, end}}")
        periods.append((schedule.parse_time(start), schedule.parse_time(end)))
    return schedule.validate_day(day, periods)


def parse_schedule(data: dict[str, Any]) -> dict[str, list[tuple[int, int]]]:
    """Days given in the action, validated; days left out are not included."""
    days: dict[str, list[tuple[int, int]]] = {}
    for name, value in data.items():
        day = _DAY_NAMES.get(str(name).strip().lower())
        if day is None:
            raise ValueError(f"Unknown day '{name}'")
        days[day] = _parse_periods(day, value)
    return days


def _thermostats(hass: HomeAssistant, entity_ids: list[str]) -> list[Thermostat]:
    registry = er.async_get(hass)
    found: list[Thermostat] = []
    for entity_id in entity_ids:
        entry = registry.async_get(entity_id)
        if entry is None or entry.platform != DOMAIN or entry.config_entry_id is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_a_thermostat",
                translation_placeholders={"entity_id": entity_id},
            )
        config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
        if config_entry is None or config_entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(f"{entity_id} is not loaded")
        house = config_entry.runtime_data.house
        thermostat = next(
            (t for peer, t in house.thermostats.items() if entry.unique_id.startswith(f"{peer}_")),
            None,
        )
        if thermostat is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_a_thermostat",
                translation_placeholders={"entity_id": entity_id},
            )
        if thermostat not in found:
            found.append(thermostat)
    return found


async def _async_set_schedule(call: ServiceCall) -> None:
    try:
        days = parse_schedule(call.data[ATTR_SCHEDULE])
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_schedule",
            translation_placeholders={"error": str(err)},
        ) from err
    thermostats = _thermostats(call.hass, call.data["entity_id"])
    # Check every target first, so a missing schedule writes nothing
    for thermostat in thermostats:
        if thermostat.schedule is None:
            raise HomeAssistantError(
                f"The schedule of {thermostat.name} hasn't been received yet"
            )
    failed: list[str] = []
    for thermostat in thermostats:
        current = thermostat.schedule or {}
        # Days left out keep each thermostat's own current periods
        week = {day: days.get(day, current.get(day, [])) for day in schedule.DAYS}
        try:
            await thermostat.set_schedule(week)
        except (DeviRegError, SDGError, OSError) as err:
            failed.append(f"{thermostat.name} ({err})")
    if failed:
        raise HomeAssistantError(
            f"Could not save the schedule to {', '.join(failed)}. The other thermostats were updated."
            if len(failed) < len(thermostats)
            else f"Could not save the schedule to {', '.join(failed)}."
        )


def async_setup_services(hass: HomeAssistant) -> None:
    if not hass.services.has_service(DOMAIN, SERVICE_SET_SCHEDULE):
        hass.services.async_register(
            DOMAIN, SERVICE_SET_SCHEDULE, _async_set_schedule, schema=SET_SCHEDULE_SCHEMA
        )
