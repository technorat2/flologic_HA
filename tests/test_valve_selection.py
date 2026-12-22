"""An account with several valves: the client pins one, the flow lets you pick."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.flologic.api import FloLogicClient
from custom_components.flologic.const import CONF_VALVE_ID, DOMAIN

from .fake_hub import FakeHub, make_hub_client, make_hub_valve


def two_valve_hub() -> FakeHub:
    """A hub whose account holds the default valve (11) and a second one (22)."""
    hub = FakeHub()
    hub.extra_valves = [make_hub_valve(id=22, uuid="uuid-2", valveFriendlyName="Barn")]
    return hub


def class_connection_patch(hub: FakeHub):
    """Patch FloLogicClient._connection for clients the config flow builds itself."""
    template = FloLogicClient(
        email="e",
        password="p",
        hub_url="https://example.test",
        device_name="n",
        device_code="c",
        device_token="t",
    )
    factory = hub.connection_factory(template)
    return patch.object(
        FloLogicClient,
        "_connection",
        lambda self, session, **kw: factory(session, **kw),
    )


def pinned_client(hub: FakeHub, valve_id: str, **kwargs) -> FloLogicClient:
    client = make_hub_client(hub, **kwargs)
    client._valve_id = valve_id
    return client


async def test_unpinned_client_keeps_the_default_valve() -> None:
    """Without a valve id the first controllable valve wins, as before."""
    hub = two_valve_hub()
    account = await make_hub_client(hub, keep_session_alive=False).async_fetch_account()
    assert account.valve["id"] == 11


async def test_pinned_client_fetches_its_valve_not_the_login_default() -> None:
    """The ValveSent that follows login is another valve; the pinned one is read."""
    hub = two_valve_hub()
    client = pinned_client(hub, "22", keep_session_alive=False)
    account = await client.async_fetch_account()
    assert account.valve["id"] == 22
    assert account.valve_name == "Barn"
    assert hub.calls["RefreshValveArray"] >= 1


async def test_pinned_client_persistent_refresh_and_pushes() -> None:
    """On a persistent session, pushes about the other valve are ignored."""
    hub = two_valve_hub()
    client = pinned_client(hub, "22")
    pushed = []
    client.set_push_callback(pushed.append)
    try:
        account = await client.async_fetch_account()
        assert account.valve["id"] == 22
        pushed.clear()
        connection = hub.connections[-1]
        connection.emit("ValveSent", make_hub_valve(id=11, mode=4))
        connection.emit("ValveSent", make_hub_valve(id=22, uuid="uuid-2", mode=4))
        await asyncio.sleep(0.05)
        assert [a.valve["id"] for a in pushed] == [22]
        assert pushed[0].valve["mode"] == 4
    finally:
        await client.async_close()


async def test_list_valves_returns_every_valve() -> None:
    """The flow's listing sees both valves, gateways excluded."""
    hub = two_valve_hub()
    hub.extra_valves.append(make_hub_valve(id=99, isZGateway=True, isZConnect=False))
    valves = await make_hub_client(hub, keep_session_alive=False).async_list_valves()
    assert sorted(v["id"] for v in valves) == [11, 22]


async def test_flow_offers_a_valve_step_for_two_valves(hass) -> None:
    """Two valves: the user picks one; its id is stored and used as unique id."""
    hub = two_valve_hub()
    with class_connection_patch(hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "e", "password": "p", "hub_url": "https://example.test"},
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "valve"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_VALVE_ID: "22"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Barn"
    assert result["data"][CONF_VALVE_ID] == "22"
    assert result["result"].unique_id == "22"


async def test_flow_skips_the_valve_step_for_one_valve(hass) -> None:
    """One valve: no extra step, but its id is still stored."""
    hub = FakeHub()
    with class_connection_patch(hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "e", "password": "p", "hub_url": "https://example.test"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_VALVE_ID] == "11"
