"""FloLogic select entities."""

from __future__ import annotations

import logging
from typing import ClassVar

from aiohttp import ClientError
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, VALVE_MODES
from .coordinator import FloLogicCoordinator
from .entity import FloLogicEntity
from .exceptions import FloLogicError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up FloLogic selects."""
    coordinator: FloLogicCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([FloLogicModeSelect(coordinator)])


class FloLogicModeSelect(FloLogicEntity, SelectEntity):
    """FloLogic valve mode selector."""

    _attr_translation_key = "valve_mode"
    _attr_options: ClassVar[list[str]] = list(VALVE_MODES)
    # Stay available while the valve is offline so a mode command (e.g. shutoff)
    # is still sent to the cloud. Home Assistant skips service calls to
    # unavailable entities, which would make the command a no-op.
    _requires_valve_online = False

    def __init__(self, coordinator: FloLogicCoordinator) -> None:
        """Initialize the select."""
        super().__init__(coordinator, "valve_mode")

    @property
    def current_option(self) -> str | None:
        """Return the current option, or None while the valve is offline."""
        if self.coordinator.data.valve_offline:
            return None
        return self.coordinator.data.mode_name

    async def async_select_option(self, option: str) -> None:
        """Set the valve mode."""
        try:
            await self.coordinator.client.async_set_mode(option)
        except (FloLogicError, TimeoutError, ClientError) as err:
            message = f"FloLogic valve mode change to {option} failed: {err}"
            _LOGGER.error("%s", message)
            raise HomeAssistantError(message) from err
        await self.coordinator.async_request_refresh()
