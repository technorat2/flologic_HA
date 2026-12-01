"""State-change commands are sent once and confirmed from the valve record."""

from __future__ import annotations

import asyncio
import gc
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.flologic import api
from custom_components.flologic.const import DOMAIN, VALVE_MODE_FLAGS
from custom_components.flologic.exceptions import FloLogicError, FloLogicTimeoutError

from .fake_hub import FakeHub, make_hub_client, make_hub_valve
from .test_valve_offline import RELEASED_ENTRY_DATA

FAST_TIMEOUT = 0.5
FAST_STEP = 0.02
FAST_REREAD_AFTER = 0.1


@pytest.fixture(autouse=True)
def fast_confirmation(monkeypatch):
    """Shrink the confirmation window so failure paths run quickly."""
    monkeypatch.setattr(api, "STATE_CHANGE_CONFIRM_TIMEOUT", FAST_TIMEOUT)
    monkeypatch.setattr(api, "STATE_CHANGE_REREAD_AFTER", FAST_REREAD_AFTER)


def drop_on(target_name: str):
    """Return an after_call hook that drops the connection after target_name."""

    def hook(connection, target):
        if target == target_name:
            connection.drop()

    return hook


# --- persistent session -----------------------------------------------------


async def test_mode_change_confirmed_by_push_without_state_change_result() -> None:
    """The cloud pushes the new valve but sends no StateChangeResult."""
    hub = FakeHub()
    client = make_hub_client(hub)

    await client.async_set_mode("bypass")

    assert hub.valve["mode"] == VALVE_MODE_FLAGS["bypass"]
    # On a new persistent connection: log in, re-read the valve before sending
    # (as before this change), send once; the push confirms it.
    assert dict(hub.calls) == {
        "Login": 1,
        "RefreshValveArray": 1,
        "RequestStateChange": 1,
    }
    await client.async_close()


async def test_mode_change_on_open_connection_io() -> None:
    """On an open connection: one read before sending, one send."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_set_mode("away")
    hub.calls.clear()

    await client.async_set_mode("home")

    assert dict(hub.calls) == {"RefreshValveArray": 1, "RequestStateChange": 1}
    await client.async_close()


async def test_command_carries_the_re_read_valve_record() -> None:
    """The valve record sent is the one read just before sending."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.valve["homeIntervalTime"] = 45  # changed in the cloud, no push

    await client.async_set_mode("away")

    assert hub.sent_valves[-1]["homeIntervalTime"] == 45
    await client.async_close()


async def test_unapplied_change_raises_after_sending_once() -> None:
    """A command the valve never shows fails instead of passing silently."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    loop = asyncio.get_running_loop()
    start = loop.time()

    with pytest.raises(FloLogicTimeoutError, match="the valve reports mode home"):
        await client.async_set_mode("bypass")

    assert loop.time() - start < FAST_TIMEOUT * 2
    # One read before sending, one send, one re-read after no confirming push.
    assert dict(hub.calls) == {
        "Login": 1,
        "RefreshValveArray": 2,
        "RequestStateChange": 1,
    }
    await client.async_close()


async def test_silence_after_send_is_reported_as_such() -> None:
    """With no update after sending, the error says so instead of a state."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    await client.async_fetch_account()

    def go_silent(connection, target):
        if target == "RequestStateChange":
            hub.respond_to_refresh = False

    hub.after_call = go_silent

    with pytest.raises(FloLogicTimeoutError, match="no valve update arrived"):
        await client.async_set_mode("bypass")
    await client.async_close()


async def test_failed_re_read_is_named_in_the_error() -> None:
    """A re-read error is reported when no update arrived."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    await client.async_fetch_account()

    async def failing_reread() -> None:
        raise FloLogicError("re-read failed xyz")

    client._async_reread_persistent = failing_reread

    with pytest.raises(FloLogicTimeoutError, match="re-read failed xyz"):
        await client.async_set_mode("bypass")
    await client.async_close()


async def test_slow_change_is_confirmed_by_re_read() -> None:
    """Without a push (a missed one), the single re-read confirms the change."""
    hub = FakeHub()
    hub.state_change_behavior = "apply_silently"
    client = make_hub_client(hub)

    await client.async_set_mode("bypass")

    assert dict(hub.calls) == {
        "Login": 1,
        "RefreshValveArray": 2,
        "RequestStateChange": 1,
    }
    await client.async_close()


async def test_push_confirms_without_waiting_for_a_slow_re_read() -> None:
    """A confirming push ends the wait even while a slow re-read is pending."""
    hub = FakeHub()
    hub.apply_delay = FAST_REREAD_AFTER * 1.5  # push after the re-read was issued
    client = make_hub_client(hub)
    await client.async_fetch_account()
    # The pre-send read answers at once; the re-read is slow, and its reply
    # (snapshotted when asked) shows the old mode.
    hub.refresh_delays = [0, FAST_TIMEOUT * 0.6]
    loop = asyncio.get_running_loop()
    start = loop.time()

    await client.async_set_mode("bypass")

    assert loop.time() - start < FAST_TIMEOUT * 0.5  # did not wait for the read
    await client.async_close()
    await asyncio.sleep(FAST_TIMEOUT * 0.6)  # let the slow reply lapse


@pytest.mark.parametrize("online", [False, 0])
async def test_offline_valve_does_not_confirm(online) -> None:
    """The cloud's record of an offline valve is not taken as confirmation."""
    hub = FakeHub(make_hub_valve(online=online))
    client = make_hub_client(hub)

    with pytest.raises(FloLogicTimeoutError, match="the valve is offline"):
        await client.async_set_mode("shutoff")

    assert hub.valve["mode"] == VALVE_MODE_FLAGS["shutoff"]  # record updated
    assert len(hub.state_changes) == 1
    await client.async_close()


async def test_water_off_flag_does_not_confirm_bypass() -> None:
    """Bypass set on a valve that is still shut off is not reported as success."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    hub.valve["mode"] = (
        VALVE_MODE_FLAGS["bypass"] | VALVE_MODE_FLAGS["flow_time_exceeded"]
    )
    client = make_hub_client(hub)

    with pytest.raises(FloLogicTimeoutError, match="valve reports mode shutoff"):
        await client.async_set_mode("bypass")
    await client.async_close()


async def test_status_flags_alongside_mode_still_confirm() -> None:
    """Non-water-off status flags reported with the mode do not block success."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    hub.valve["mode"] = VALVE_MODE_FLAGS["away"] | VALVE_MODE_FLAGS["auto_away"]
    client = make_hub_client(hub)

    await client.async_set_mode("away")
    await client.async_close()


async def test_other_valve_update_does_not_confirm() -> None:
    """An update for a different valve id is not taken as this valve's state."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    await client.async_fetch_account()

    def push_other_valve(connection, target):
        if target == "RequestStateChange":
            connection.emit("ValveSent", make_hub_valve(id=12, uuid="u2", mode=4))

    hub.after_call = push_other_valve

    with pytest.raises(FloLogicTimeoutError):
        await client.async_set_mode("bypass")
    await client.async_close()


async def test_setting_confirmed_by_payload_field_with_rounding() -> None:
    """Setting actions are confirmed by the same field, allowing for rounding."""
    hub = FakeHub()
    client = make_hub_client(hub)

    await client.async_request_state_change({"bypassTime": 300})
    assert hub.valve["bypassTime"] == 300

    hub.state_change_behavior = "ignore"
    hub.valve["dripRate"] = 2.5
    await client.async_request_state_change({"dripRate": 2.505})
    with pytest.raises(FloLogicTimeoutError, match=r"dripRate 2\.52"):
        await client.async_request_state_change({"dripRate": 2.52})
    await client.async_close()


async def test_send_failure_is_reported_and_not_retried() -> None:
    """A failed write is reported as possibly delivered and never re-sent."""
    hub = FakeHub()
    hub.fail_send_after_delivery = {"RequestStateChange"}
    client = make_hub_client(hub)

    with pytest.raises(FloLogicError, match="may or may not have been delivered"):
        await client.async_set_mode("bypass")
    assert len(hub.state_changes) == 1
    # The failed connection is dropped, as the original retry wrapper did.
    assert client._persistent_connection is None
    assert hub.connections[0].closed
    await client.async_close()


async def test_failed_read_before_sending_is_retried_on_a_new_connection() -> None:
    """A failed pre-send read is retried by the existing retry; one send.

    Before this change the same drop ended in CancelledError instead.
    """
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    first = hub.connections[0]

    def drop_first_refresh(connection, target):
        if target == "RefreshValveArray" and connection is first:
            connection.drop()

    hub.after_call = drop_first_refresh

    await client.async_set_mode("bypass")

    assert hub.calls["Login"] == 2
    assert len(hub.state_changes) == 1
    await client.async_close()


async def test_drop_after_send_confirms_once_reconnected(monkeypatch) -> None:
    """After a drop, the existing reconnect restores the session; the valve
    record its login reports confirms the change. Nothing is re-sent."""
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args):
        await real_sleep(delay / 100 if delay >= 5 else delay, *args)

    monkeypatch.setattr(api.asyncio, "sleep", fast_sleep)
    hub = FakeHub()
    hub.state_change_behavior = "apply_silently"
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.after_call = drop_on("RequestStateChange")

    await client.async_set_mode("bypass")

    assert len(hub.state_changes) == 1
    assert hub.calls["Login"] == 2
    await client.async_close()


async def test_background_reconnect_does_not_cancel_a_command(monkeypatch) -> None:
    """Regression: the reconnect task closed the connection a command was using.

    The server drops the websocket, which schedules a background reconnect. A
    mode change opens a new connection meanwhile; when the reconnect task wakes
    it must reuse that connection, not close it under the in-flight command.
    """
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args):
        await real_sleep(delay / 100 if delay >= 5 else delay, *args)

    monkeypatch.setattr(api.asyncio, "sleep", fast_sleep)
    hub = FakeHub()
    hub.apply_delay = 0.15  # push after the reconnect task wakes (5 s / 100)
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.connections[0].drop()
    for _ in range(3):  # let the reader see the drop and schedule the reconnect
        await real_sleep(0)
    assert client._reconnect_task is not None

    await client.async_set_mode("bypass")
    await real_sleep(0.1)

    assert client._reconnect_task.done()
    assert len(hub.state_changes) == 1
    assert hub.calls["Login"] == 2
    assert not hub.connections[1].closed
    await client.async_close()


async def test_closing_a_connection_fails_its_waiters() -> None:
    """Pending waiters get FloLogicError, not cancellation, when closed."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    connection = hub.connections[0]
    waiter = connection.wait_for("NeverSent")

    await connection.close()

    assert isinstance(waiter.exception(), FloLogicError)
    await client.async_close()


async def test_abandoned_waiter_error_is_not_logged(caplog) -> None:
    """A failed waiter nobody awaits is not logged as never retrieved."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.connections[0].wait_for("NeverSent")

    await client.async_close()
    gc.collect()
    await asyncio.sleep(0)

    assert "never retrieved" not in caplog.text


async def test_close_during_pre_send_read_sends_nothing_and_leaks_nothing() -> None:
    """Unloading while the valve is read before sending: no send, no reconnect."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.refresh_delays = [1.0]
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(0.05)

    await client.async_close()

    with pytest.raises(FloLogicError, match="shutting down"):
        await task
    assert hub.state_changes == []
    assert client._persistent_connection is None
    assert len(hub.connections) == 1
    assert hub.connections[0].closed
    await asyncio.sleep(1.0)  # let the delayed reply lapse


async def test_close_during_poll_does_not_reconnect() -> None:
    """Unloading during a coordinator poll does not open a new connection."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    hub.refresh_delays = [1.0]
    poll = asyncio.create_task(client.async_fetch_account())
    await asyncio.sleep(0.05)

    await client.async_close()

    with pytest.raises(FloLogicError):
        await poll
    assert client._persistent_connection is None
    assert len(hub.connections) == 1
    await asyncio.sleep(1.0)


async def test_close_during_login_sends_nothing_and_leaks_nothing() -> None:
    """A command logging in when unload starts sends nothing and keeps nothing."""
    hub = FakeHub()
    hub.login_delay = 0.2
    client = make_hub_client(hub)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(0.05)  # the login is in flight

    await client.async_close()

    with pytest.raises(FloLogicError):
        await task
    await asyncio.sleep(0.3)
    assert hub.state_changes == []
    assert client._persistent_connection is None
    assert all(connection.closed for connection in hub.connections)


async def test_close_just_before_sending_sends_nothing() -> None:
    """If unload starts after the pre-send read, nothing is sent."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    real_prepare = client._async_prepare_state_change

    async def prepare_then_close(connection):
        result = await real_prepare(connection)
        client._closing = True  # unload began during the read
        return result

    client._async_prepare_state_change = prepare_then_close

    with pytest.raises(FloLogicError, match="nothing was sent"):
        await client.async_set_mode("bypass")
    assert hub.state_changes == []
    client._closing = False
    await client.async_close()


async def test_connection_closed_right_after_pre_send_read_is_retried() -> None:
    """If the connection closes after the pre-send read, the read is retried on a
    new connection (nothing was sent yet), then the command is sent once."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    first = hub.connections[0]
    real_refresh = client._refresh_persistent_valve

    async def refresh_then_drop(connection, *args, **kwargs):
        result = await real_refresh(connection, *args, **kwargs)
        if connection is first and not hub.state_changes:
            first.drop()
            await asyncio.sleep(0)
        return result

    client._refresh_persistent_valve = refresh_then_drop

    await client.async_set_mode("bypass")

    assert len(hub.state_changes) == 1
    assert hub.calls["Login"] == 2
    await client.async_close()


async def test_command_that_changes_nothing_confirms_at_once() -> None:
    """Setting the mode the valve already has does not wait for an update."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    await client.async_fetch_account()
    loop = asyncio.get_running_loop()
    start = loop.time()

    await client.async_set_mode("home")

    assert loop.time() - start < FAST_REREAD_AFTER / 2
    assert len(hub.state_changes) == 1
    await client.async_close()


async def test_send_on_a_closed_connection_says_nothing_was_sent() -> None:
    """A connection already closed when sending means nothing was sent."""
    hub = FakeHub()
    client = make_hub_client(hub)
    await client.async_fetch_account()
    connection = hub.connections[0]
    await connection.close()

    with pytest.raises(FloLogicError, match="nothing was sent"):
        await client._send_state_change(connection, {"id": 7}, hub.valve, {"mode": 4})
    assert hub.state_changes == []
    await client.async_close()


async def test_own_cancellation_still_propagates() -> None:
    """Cancelling the caller's task is not converted into a FloLogicError."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(FAST_STEP * 3)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await client.async_close()


async def test_close_during_confirmation_ends_it_promptly() -> None:
    """Unloading during a confirmation ends it with an error naming the send."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(FAST_STEP * 3)
    loop = asyncio.get_running_loop()
    start = loop.time()

    await client.async_close()

    with pytest.raises(FloLogicError, match=r"sent mode bypass once.*shutting down"):
        await task
    assert loop.time() - start < FAST_STEP * 5
    await asyncio.sleep(0.05)
    assert all(connection.closed for connection in hub.connections)


# --- temporary session --------------------------------------------------------


async def test_temporary_session_mode_change_is_confirmed() -> None:
    """Without the persistent session: log in, send once; the cloud's update on
    the command's own connection confirms it."""
    hub = FakeHub()
    client = make_hub_client(hub, keep_session_alive=False)

    await client.async_set_mode("bypass")

    assert dict(hub.calls) == {"Login": 1, "RequestStateChange": 1}
    assert hub.connections[0].closed


async def test_temporary_session_close_ends_confirmation() -> None:
    """Without the persistent session, unloading also ends a confirmation."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub, keep_session_alive=False)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(FAST_STEP * 3)
    loop = asyncio.get_running_loop()
    start = loop.time()

    await client.async_close()

    with pytest.raises(FloLogicError, match="shutting down"):
        await task
    assert loop.time() - start < FAST_STEP * 5
    assert hub.connections[0].closed


async def test_temporary_session_close_during_re_read_is_not_success() -> None:
    """Unloading while a re-read is in flight ends the wait at once, as failed."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    hub.refresh_delays = [0.5]  # the re-read's reply is slow
    client = make_hub_client(hub, keep_session_alive=False)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(FAST_REREAD_AFTER + 0.05)  # the re-read is in flight
    assert hub.calls["RefreshValveArray"] == 1
    loop = asyncio.get_running_loop()
    start = loop.time()

    await client.async_close()

    with pytest.raises(FloLogicError, match="shutting down"):
        await task
    assert loop.time() - start < 0.1
    await asyncio.sleep(0.5)


async def test_temporary_session_command_after_close_sends_nothing() -> None:
    """Without the persistent session, nothing is sent once closing."""
    hub = FakeHub()
    hub.login_delay = 0.1
    client = make_hub_client(hub, keep_session_alive=False)
    task = asyncio.create_task(client.async_set_mode("bypass"))
    await asyncio.sleep(0.05)  # logging in

    await client.async_close()

    with pytest.raises(FloLogicError, match="nothing was sent"):
        await task
    assert hub.state_changes == []


async def test_temporary_session_unapplied_change_raises() -> None:
    """Without the persistent session, an unconfirmed command also fails."""
    hub = FakeHub()
    hub.state_change_behavior = "ignore"
    client = make_hub_client(hub, keep_session_alive=False)

    with pytest.raises(FloLogicTimeoutError, match="the valve reports mode home"):
        await client.async_set_mode("bypass")
    assert len(hub.state_changes) == 1
    assert hub.connections[0].closed


# --- through Home Assistant ---------------------------------------------------


async def test_unload_during_poll_is_quiet(hass, caplog) -> None:
    """Unloading while a poll is in flight logs no error, as before."""
    hub = FakeHub()
    entry = await setup_with_hub(hass, hub)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    hub.refresh_delays = [1.0]
    refresh = hass.async_create_task(coordinator.async_refresh())
    await asyncio.sleep(0.05)

    await hass.config_entries.async_unload(entry.entry_id)
    await refresh
    await hass.async_block_till_done()

    assert "Error fetching flologic data" not in caplog.text
    await asyncio.sleep(1.0)


async def setup_with_hub(hass, hub: FakeHub):
    """Load the integration with a real client talking to the fake hub."""
    client = make_hub_client(hub)
    # Entry data and options as left by the integration's one-time migrations,
    # so setup does not reload the entry and replace the client.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11",
        data=RELEASED_ENTRY_DATA,
        options={"keep_session_alive": True},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.flologic.FloLogicClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_select_reports_unconfirmed_mode_as_error(hass) -> None:
    """An unconfirmed mode change raises an error from the service call.

    Before this change the call ended in CancelledError, which stops a calling
    script without an error and skips its later steps.
    """
    hub = FakeHub()
    entry = await setup_with_hub(hass, hub)
    entity_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, "uuid-1_valve_mode"
    )

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": entity_id, "option": "bypass"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "bypass"

    hub.state_change_behavior = "ignore"
    with pytest.raises(HomeAssistantError, match="sent mode home once, but it was"):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": "home"},
            blocking=True,
        )
    assert hub.calls["RequestStateChange"] == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_setting_action_is_confirmed_through_home_assistant(hass) -> None:
    """The setting actions use the same send-once-and-confirm path."""
    hub = FakeHub()
    entry = await setup_with_hub(hass, hub)

    await hass.services.async_call(
        DOMAIN, "set_bypass_time", {"minutes": 300}, blocking=True
    )
    assert hub.valve["bypassTime"] == 300

    hub.state_change_behavior = "ignore"
    with pytest.raises(HomeAssistantError, match="bypassTime 240"):
        await hass.services.async_call(
            DOMAIN, "set_bypass_time", {"minutes": 240}, blocking=True
        )
    assert hub.calls["RequestStateChange"] == 2
    await hass.config_entries.async_unload(entry.entry_id)


def test_documented_time_bounds(monkeypatch) -> None:
    """Pin the confirmation timings the README documents."""
    monkeypatch.undo()
    assert api.STATE_CHANGE_CONFIRM_TIMEOUT == 30
    assert api.STATE_CHANGE_REREAD_AFTER == 10
