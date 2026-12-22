"""Withhold valve-reported values while the cloud reports the valve offline."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.flologic.api import FloLogicClient
from custom_components.flologic.const import DOMAIN
from custom_components.flologic.exceptions import FloLogicError

from .test_api_reliability import make_account, make_client, make_valve

# Entities that stay available while the valve is offline: the cloud's Online
# report itself, cloud-held account data, and integration diagnostics. The
# notification_* flags are the user's notification settings, not valve state.
ACCOUNT_LEVEL_UNIQUE_ID_SUFFIXES = {
    "online",
    "active_scheduler_events",
    "notification_history_count",
    "last_update_source",
}

# The single-valve registry that v0.1.13 creates for a fresh install, captured by
# running the released code: (domain, unique_id suffix, disabled by integration).
RELEASED_REGISTRY = [
    ("binary_sensor", "advance_shutoff_warning", False),
    ("binary_sensor", "critical_fault_event", False),
    ("binary_sensor", "notification_advance_shutoff", False),
    ("binary_sensor", "notification_always", True),
    ("binary_sensor", "notification_auto_away", True),
    ("binary_sensor", "notification_auto_shutoff", True),
    ("binary_sensor", "notification_connection_change", False),
    ("binary_sensor", "notification_critical_error", True),
    ("binary_sensor", "notification_delay_away", True),
    ("binary_sensor", "notification_general_alert", True),
    ("binary_sensor", "notification_guest_mode", True),
    ("binary_sensor", "notification_mode_change", False),
    ("binary_sensor", "notification_never", True),
    ("binary_sensor", "notification_no_flow", True),
    ("binary_sensor", "online", False),
    ("binary_sensor", "warning_alert_event", False),
    ("binary_sensor", "water_off_event", False),
    ("select", "valve_mode", False),
    ("sensor", "active_scheduler_events", True),
    ("sensor", "auto_away", False),
    ("sensor", "away_flow_limit", False),
    ("sensor", "battery", False),
    ("sensor", "bypass_time", False),
    ("sensor", "current_flow", False),
    ("sensor", "flow_elapsed", False),
    ("sensor", "flow_sensitivity", False),
    ("sensor", "flow_started_at", True),
    ("sensor", "flow_state", False),
    ("sensor", "home_flow_limit", False),
    ("sensor", "last_update_source", False),
    ("sensor", "low_temperature_alert", False),
    ("sensor", "low_temperature_shutoff", False),
    ("sensor", "mode", False),
    ("sensor", "no_flow_notice", False),
    ("sensor", "notification_history_count", True),
    ("sensor", "pre_alert_notice", False),
    ("sensor", "shutoff_countdown", False),
    ("sensor", "signal_strength", True),
    ("sensor", "temperature", False),
]

# Config entry data that v0.1.13 leaves behind after its one-time migrations.
RELEASED_ENTRY_DATA = {
    "email": "user@example.com",
    "password": "secret",
    "device_name": "Home Assistant test home",
    "device_code": "AND-test",
    "device_token": "token",
    "device_identity_version": 1,
    "options_defaults_version": 1,
    "hidden_entity_defaults_version": 1,
}


def flowing_valve(**overrides) -> dict:
    """Build a valve payload with an active flow event."""
    values = {
        "flowState": 4,
        "currentFlow": 12,
        "temperature": 59,
        "batteryLevel": 100,
        "homeIntervalTime": 30,
        "lastNewFlow": "2099-01-01T00:00:00Z",
    }
    values.update(overrides)
    return make_valve(**values)


async def setup_entry(hass, valve: dict, *, entry: MockConfigEntry | None = None):
    """Load the integration with a mocked client returning the given valve."""
    if entry is None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="11",
            data={"email": "user@example.com", "password": "secret"},
        )
        entry.add_to_hass(hass)
    client = MagicMock(spec=FloLogicClient)
    client.async_fetch_account.return_value = make_account(valve)
    with patch("custom_components.flologic.FloLogicClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, client


def entity_states(hass, entry) -> dict[str, str]:
    """Return enabled entity states keyed by unique-ID suffix."""
    registry = er.async_get(hass)
    states = {}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.disabled_by is not None:
            continue
        state = hass.states.get(entity.entity_id)
        assert state is not None, entity.entity_id
        states[entity.unique_id.removeprefix("uuid-1_")] = state.state
    return states


def coordinator_for(hass, entry):
    """Return the entry's coordinator."""
    return hass.data[DOMAIN][entry.entry_id]


def assert_offline_states(states: dict[str, str]) -> None:
    """Valve values are withheld; account values and the select stay usable."""
    for suffix, state in states.items():
        if suffix in ACCOUNT_LEVEL_UNIQUE_ID_SUFFIXES or suffix.startswith(
            "notification_"
        ):
            assert state != STATE_UNAVAILABLE, suffix
        elif suffix == "valve_mode":
            assert state == STATE_UNKNOWN
        else:
            assert state == STATE_UNAVAILABLE, suffix
    assert states["online"] == "off"


async def test_offline_at_startup_withholds_valve_values(hass) -> None:
    """First run while offline never publishes the cloud's stale valve values."""
    entry, _client = await setup_entry(hass, flowing_valve(online=False))

    assert_offline_states(entity_states(hass, entry))

    await hass.config_entries.async_unload(entry.entry_id)


async def test_online_valve_is_unchanged(hass) -> None:
    """An online valve reports exactly as before."""
    entry, _client = await setup_entry(hass, flowing_valve())

    states = entity_states(hass, entry)
    assert STATE_UNAVAILABLE not in states.values()
    assert states["online"] == "on"
    assert states["valve_mode"] == "home"
    assert states["current_flow"] == "12"
    assert states["battery"] == "100"

    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("online", [0, ""])
async def test_falsy_online_values_count_as_offline(hass, online) -> None:
    """Any reported falsy Online value withholds valve values."""
    entry, _client = await setup_entry(hass, flowing_valve(online=online))

    states = entity_states(hass, entry)
    assert states["current_flow"] == STATE_UNAVAILABLE
    assert states["valve_mode"] == STATE_UNKNOWN

    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("online", [None, "missing"])
async def test_unreported_online_flag_keeps_previous_behavior(hass, online) -> None:
    """Only an explicit offline report withholds values."""
    valve = flowing_valve()
    if online == "missing":
        del valve["online"]
    else:
        valve["online"] = online
    entry, _client = await setup_entry(hass, valve)

    states = entity_states(hass, entry)
    assert states["current_flow"] == "12"
    assert states["valve_mode"] == "home"
    assert states["online"] == STATE_UNKNOWN

    await hass.config_entries.async_unload(entry.entry_id)


async def test_push_transitions_offline_and_back(hass) -> None:
    """Pushed valve updates toggle availability without any extra cloud calls."""
    entry, client = await setup_entry(hass, flowing_valve())
    coordinator = coordinator_for(hass, entry)
    fetches = client.async_fetch_account.await_count

    coordinator.async_set_updated_data(
        make_account(flowing_valve(online=False), update_source="push")
    )
    await hass.async_block_till_done()
    assert_offline_states(entity_states(hass, entry))

    coordinator.async_set_updated_data(
        make_account(flowing_valve(currentFlow=3), update_source="push")
    )
    await hass.async_block_till_done()
    states = entity_states(hass, entry)
    assert STATE_UNAVAILABLE not in states.values()
    assert states["current_flow"] == "3"
    assert states["valve_mode"] == "home"

    assert client.async_fetch_account.await_count == fetches
    client.async_request_state_change.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_poll_transitions_offline_and_back(hass) -> None:
    """Polled snapshots toggle availability with one fetch per refresh."""
    entry, client = await setup_entry(hass, flowing_valve())
    coordinator = coordinator_for(hass, entry)
    fetches = client.async_fetch_account.await_count

    client.async_fetch_account.return_value = make_account(flowing_valve(online=False))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert_offline_states(entity_states(hass, entry))

    client.async_fetch_account.return_value = make_account(flowing_valve())
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert STATE_UNAVAILABLE not in entity_states(hass, entry).values()

    assert client.async_fetch_account.await_count == fetches + 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_poll_still_makes_everything_unavailable(hass) -> None:
    """A failed cloud update keeps the existing all-unavailable behavior."""
    entry, client = await setup_entry(hass, flowing_valve())
    coordinator = coordinator_for(hass, entry)

    client.async_fetch_account.side_effect = FloLogicError("cloud down")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert set(entity_states(hass, entry).values()) == {STATE_UNAVAILABLE}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_going_offline_mid_flow_stops_local_ticking(hass) -> None:
    """Locally ticking flow entities go unavailable instead of reading zero."""
    entry, _client = await setup_entry(hass, flowing_valve())
    coordinator = coordinator_for(hass, entry)
    registry = er.async_get(hass)
    ticking_ids = [
        registry.async_get_entity_id(domain, DOMAIN, f"uuid-1_{key}")
        for domain, key in (
            ("sensor", "flow_elapsed"),
            ("sensor", "shutoff_countdown"),
            ("binary_sensor", "advance_shutoff_warning"),
        )
    ]
    entity_component = hass.data["entity_components"]
    ticking = [
        entity_component[entity_id.split(".")[0]].get_entity(entity_id)
        for entity_id in ticking_ids
    ]
    assert all(entity._unsub_tick is not None for entity in ticking)

    coordinator.async_set_updated_data(
        make_account(flowing_valve(online=False), update_source="push")
    )
    await hass.async_block_till_done()

    assert all(entity._unsub_tick is None for entity in ticking)
    for entity_id in ticking_ids:
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    await hass.config_entries.async_unload(entry.entry_id)


async def test_mode_command_is_still_sent_while_offline(hass) -> None:
    """A mode change while offline is sent, then refreshed once."""
    entry, client = await setup_entry(hass, flowing_valve(online=False))
    entity_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, "uuid-1_valve_mode"
    )
    fetches = client.async_fetch_account.await_count

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": entity_id, "option": "shutoff"},
        blocking=True,
    )

    client.async_set_mode.assert_awaited_once_with("shutoff")
    assert client.async_fetch_account.await_count == fetches + 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_mode_command_transport_failure_raises(hass) -> None:
    """A mode command the client fails to send is reported, not refreshed."""
    entry, client = await setup_entry(hass, flowing_valve(online=False))
    client.async_set_mode.side_effect = FloLogicError("valve offline")
    entity_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, "uuid-1_valve_mode"
    )
    fetches = client.async_fetch_account.await_count

    with pytest.raises(HomeAssistantError, match="valve offline"):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": "shutoff"},
            blocking=True,
        )
    assert client.async_fetch_account.await_count == fetches
    await hass.config_entries.async_unload(entry.entry_id)


async def test_fresh_install_io_matches_released_version(hass) -> None:
    """Availability is computed from cached data: setup I/O is unchanged."""
    entry, client = await setup_entry(hass, flowing_valve(online=False))

    # v0.1.13 performs two account fetches and no writes for a fresh install.
    assert client.async_fetch_account.await_count == 2
    client.async_request_state_change.assert_not_awaited()
    client.async_set_mode.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_upgrade_from_released_registry(hass) -> None:
    """An install created by v0.1.13 keeps its entities and gains offline handling."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11",
        data=RELEASED_ENTRY_DATA,
        options={"keep_session_alive": True},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    expected_entity_ids = {}
    for domain, suffix, disabled in RELEASED_REGISTRY:
        # A user who re-enabled a hidden entity must keep it enabled.
        user_enabled = suffix == "signal_strength"
        registry_entry = registry.async_get_or_create(
            domain,
            DOMAIN,
            f"uuid-1_{suffix}",
            config_entry=entry,
            suggested_object_id=f"g_connect_1_{suffix}",
            disabled_by=(
                er.RegistryEntryDisabler.INTEGRATION
                if disabled and not user_enabled
                else None
            ),
        )
        expected_entity_ids[registry_entry.unique_id] = registry_entry.entity_id

    entry, client = await setup_entry(hass, flowing_valve(online=False), entry=entry)

    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {e.unique_id: e.entity_id for e in entries} == expected_entity_ids
    assert (
        registry.async_get(expected_entity_ids["uuid-1_signal_strength"]).disabled_by
        is None
    )
    states = entity_states(hass, entry)
    assert_offline_states(states)
    assert states["signal_strength"] == STATE_UNAVAILABLE
    # Migrations are already done, so the upgrade adds no reload or extra fetch.
    assert client.async_fetch_account.await_count == 1
    assert entry.data == RELEASED_ENTRY_DATA

    await hass.config_entries.async_unload(entry.entry_id)


async def test_every_entity_classified_including_hidden_ones(hass) -> None:
    """Hidden-by-default entities follow the same offline rule when enabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11",
        data=RELEASED_ENTRY_DATA,
        options={"keep_session_alive": True},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for domain, suffix, _disabled in RELEASED_REGISTRY:
        registry.async_get_or_create(
            domain, DOMAIN, f"uuid-1_{suffix}", config_entry=entry
        )

    entry, _client = await setup_entry(hass, flowing_valve(online=False), entry=entry)

    states = entity_states(hass, entry)
    assert len(states) == len(RELEASED_REGISTRY)
    assert_offline_states(states)
    await hass.config_entries.async_unload(entry.entry_id)


def test_real_push_path_carries_offline_report() -> None:
    """A pushed offline valve record from the cloud client reaches entities."""
    client = make_client()
    valve = make_valve()
    client._persistent_user = {"id": 7}
    client._persistent_valve = valve
    client._persistent_devices = [valve]
    client._last_account = make_account(valve)
    received = []
    client.set_push_callback(received.append)

    client._handle_persistent_event("ValveSent", [make_valve(online=False)])

    assert received[-1].valve_offline is True
    assert received[-1].update_source == "push"

    client._handle_persistent_event("ValveArraySent", [[make_valve(online=True)]])

    assert received[-1].valve_offline is False
