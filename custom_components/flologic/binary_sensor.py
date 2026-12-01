"""FloLogic binary sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import (
    CRITICAL_MODE_FLAGS,
    DOMAIN,
    MODE_FLAG_NAMES,
    NOTIFICATION_FLAGS,
    WARNING_ALERT_MODE_FLAGS,
    WATER_OFF_MODE_FLAGS,
)
from .coordinator import FloLogicCoordinator
from .entity import FloLogicEntity

HIDDEN_BY_DEFAULT_NOTIFICATION_FLAGS = {
    "always",
    "auto_away",
    "auto_shutoff",
    "critical_error",
    "delay_away",
    "general_alert",
    "guest_mode",
    "never",
    "no_flow",
}


@dataclass(frozen=True, kw_only=True)
class FloLogicBinarySensorDescription(BinarySensorEntityDescription):
    """FloLogic binary sensor description."""

    source: str
    requires_valve_online: bool = True


BINARY_SENSORS: tuple[FloLogicBinarySensorDescription, ...] = (
    FloLogicBinarySensorDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        source="online",
        requires_valve_online=False,
    ),
    FloLogicBinarySensorDescription(
        key="advance_shutoff_warning",
        translation_key="advance_shutoff_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        source="advance_shutoff_warning",
    ),
    FloLogicBinarySensorDescription(
        key="water_off_event",
        translation_key="water_off_event",
        device_class=BinarySensorDeviceClass.PROBLEM,
        source="water_off_event",
    ),
    FloLogicBinarySensorDescription(
        key="warning_alert_event",
        translation_key="warning_alert_event",
        device_class=BinarySensorDeviceClass.PROBLEM,
        source="warning_alert_event",
    ),
    FloLogicBinarySensorDescription(
        key="critical_fault_event",
        translation_key="critical_fault_event",
        device_class=BinarySensorDeviceClass.PROBLEM,
        source="critical_fault_event",
    ),
    *(
        FloLogicBinarySensorDescription(
            key=f"notification_{name}",
            translation_key=f"notification_{name}",
            entity_registry_enabled_default=(
                name not in HIDDEN_BY_DEFAULT_NOTIFICATION_FLAGS
            ),
            source=name,
            requires_valve_online=False,
        )
        for name in NOTIFICATION_FLAGS
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up FloLogic binary sensors."""
    coordinator: FloLogicCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        FloLogicLocallyTickingBinarySensor(coordinator, description)
        if description.key == "advance_shutoff_warning"
        else FloLogicBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
    )


class FloLogicBinarySensor(FloLogicEntity, BinarySensorEntity):
    """FloLogic binary sensor."""

    entity_description: FloLogicBinarySensorDescription

    def __init__(
        self,
        coordinator: FloLogicCoordinator,
        description: FloLogicBinarySensorDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._requires_valve_online = description.requires_valve_online

    @property
    def is_on(self) -> bool | None:
        """Return the binary sensor state."""
        if self.entity_description.source == "online":
            return self.coordinator.data.valve.get("online")
        if self.entity_description.source == "advance_shutoff_warning":
            return self.coordinator.data.advance_shutoff_warning
        if self.entity_description.source == "water_off_event":
            return self._has_any_mode_flag(WATER_OFF_MODE_FLAGS)
        if self.entity_description.source == "warning_alert_event":
            return self._has_any_mode_flag(WARNING_ALERT_MODE_FLAGS)
        if self.entity_description.source == "critical_fault_event":
            return self._has_any_mode_flag(CRITICAL_MODE_FLAGS)
        return self.coordinator.data.notification_flags.get(
            self.entity_description.source
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic details for grouped trouble sensors."""
        if self.entity_description.source == "water_off_event":
            return self._trouble_attributes(WATER_OFF_MODE_FLAGS)
        if self.entity_description.source == "warning_alert_event":
            return self._trouble_attributes(WARNING_ALERT_MODE_FLAGS)
        if self.entity_description.source == "critical_fault_event":
            return self._trouble_attributes(CRITICAL_MODE_FLAGS)
        return None

    def _has_any_mode_flag(self, flags: tuple[int, ...]) -> bool:
        """Return whether the current valve mode contains any provided flag."""
        mode = self._mode_value
        if mode is None:
            return False
        return any(mode & flag for flag in flags)

    def _trouble_attributes(self, flags: tuple[int, ...]) -> dict[str, Any]:
        """Return active mode flags for a grouped trouble sensor."""
        mode = self._mode_value
        active_flags = [
            MODE_FLAG_NAMES[flag] for flag in flags if mode is not None and mode & flag
        ]
        return {
            "raw_mode": mode,
            "active_mode_flags": active_flags,
        }

    @property
    def _mode_value(self) -> int | None:
        """Return the current raw valve mode as an integer."""
        mode = self.coordinator.data.valve.get("mode")
        try:
            return int(mode)
        except (TypeError, ValueError):
            return None


class FloLogicLocallyTickingBinarySensor(FloLogicBinarySensor):
    """FloLogic binary sensor that updates locally while water is flowing."""

    _unsub_tick: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Start local ticking when added to Home Assistant."""
        await super().async_added_to_hass()
        self._sync_tick_timer()

    async def async_will_remove_from_hass(self) -> None:
        """Stop local ticking when removed."""
        self._stop_tick_timer()
        await super().async_will_remove_from_hass()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        super()._handle_coordinator_update()
        self._sync_tick_timer()

    def _sync_tick_timer(self) -> None:
        """Start or stop the local one-second tick."""
        if self.coordinator.data.is_water_flowing:
            if self._unsub_tick is None:
                self._schedule_next_tick()
        else:
            self._stop_tick_timer()

    def _schedule_next_tick(self) -> None:
        """Schedule the next local state write."""
        self._unsub_tick = async_call_later(self.hass, 1, self._handle_tick)

    def _stop_tick_timer(self) -> None:
        """Stop the local tick timer."""
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None

    def _handle_tick(self, _now: Any) -> None:
        """Refresh the local warning value."""
        self._unsub_tick = None
        if not self.coordinator.data.is_water_flowing:
            self._stop_tick_timer()
            self.schedule_update_ha_state()
            return
        self.schedule_update_ha_state()
        self._schedule_next_tick()
