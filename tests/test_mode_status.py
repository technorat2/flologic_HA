"""Mode sensor naming for FloLogic mode flags."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.flologic.api import FloLogicClient
from custom_components.flologic.const import DOMAIN

from .test_api_reliability import make_account, make_valve


@pytest.mark.parametrize(
    ("raw_mode", "expected"),
    [
        # Raw values reported by a valve in the field, unchanged by this mapping.
        (1, "home"),
        (4, "bypass"),
        (16, "disabled"),
        (40, "flow_time_exceeded"),
        (0, "unknown_0"),
        # Override (2048): the valve is not monitoring flow, so the flow timer can't
        # close it. Named only where it was previously unknown_<raw>.
        (2048, "override"),
        (2048 | 4096, "override"),
        # Combinations that already had a name keep it.
        (2048 | 1, "home"),
        (2048 | 16, "disabled"),
        (2048 | 8, "shutoff"),
        (2048 | 64, "external_leak"),
        (2048 | 131072, "valve_failure"),
        (2048 | 16384, "error"),
        # Never observed and its meaning is undocumented: left unnamed.
        (4194304, "unknown_4194304"),
    ],
)
def test_mode_status_name(raw_mode: int, expected: str) -> None:
    """Mode flags map to the expected mode sensor state."""
    assert make_account(make_valve(mode=raw_mode)).mode_status_name == expected


def test_override_is_not_a_controllable_mode() -> None:
    """Override is reported, not selectable: the select's mode stays unknown."""
    account = make_account(make_valve(mode=2048))

    assert account.mode_name is None
    assert account.mode_flag_names == ["override"]


async def test_override_mode_entities(hass) -> None:
    """An overridden valve shows override on the Mode sensor, with no extra I/O."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11",
        data={"email": "user@example.com", "password": "secret"},
    )
    entry.add_to_hass(hass)
    client = MagicMock(spec=FloLogicClient)
    client.async_fetch_account.return_value = make_account(make_valve(mode=2048))
    with patch("custom_components.flologic.FloLogicClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    registry = er.async_get(hass)

    mode = hass.states.get(
        registry.async_get_entity_id("sensor", DOMAIN, "uuid-1_mode")
    )
    assert mode.state == "override"
    assert mode.attributes["raw_mode"] == 2048
    assert mode.attributes["mode_flags"] == ["override"]
    assert mode.attributes["controllable_mode"] is None
    select = hass.states.get(
        registry.async_get_entity_id("select", DOMAIN, "uuid-1_valve_mode")
    )
    assert select.state == STATE_UNKNOWN
    # Same as v0.1.13 for a fresh install: two account fetches, no writes.
    assert client.async_fetch_account.await_count == 2
    client.async_request_state_change.assert_not_awaited()

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
