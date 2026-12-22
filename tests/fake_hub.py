"""In-memory stand-in for the FloLogic SignalR hub used by client tests."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from types import SimpleNamespace
from typing import Any

import aiohttp

from custom_components.flologic.api import (
    _RECORD_SEPARATOR,
    FloLogicClient,
    FloLogicConnection,
)


def make_hub_valve(**overrides: Any) -> dict[str, Any]:
    """Build a representative single-valve cloud payload."""
    valve: dict[str, Any] = {
        "id": 11,
        "uuid": "uuid-1",
        "isZConnect": True,
        "isZGateway": False,
        "mode": 1,
        "online": True,
        "flowState": 1,
        "deviceTypeName": "Connect",
        "homeIntervalTime": 30,
        "bypassTime": 330,
    }
    valve.update(overrides)
    return valve


class FakeHub:
    """Answers hub invocations the way the FloLogic cloud was observed to.

    The cloud applies a RequestStateChange and pushes the updated valve with
    ValveSent; it was not observed to send a StateChangeResult event.
    """

    def __init__(self, valve: dict[str, Any] | None = None) -> None:
        """Initialize the hub."""
        self.valve = valve or make_hub_valve()
        self.user = {"id": 7, "relogToken": "relog"}
        self.calls: Counter[str] = Counter()
        self.state_changes: list[dict[str, Any]] = []
        # The valve record sent with each RequestStateChange.
        self.sent_valves: list[dict[str, Any]] = []
        # How the hub handles RequestStateChange: "apply" (push ValveSent with
        # the new state), "apply_silently" (apply without pushing), "ignore".
        self.state_change_behavior = "apply"
        self.apply_delay = 0.0
        self.send_state_change_result = False
        self.respond_to_refresh = True
        self.connections: list[FakeConnection] = []
        self.fail_open = False
        self.login_delay = 0.0
        # Other devices listed before this valve in ValveArraySent replies.
        self.extra_valves: list[dict[str, Any]] = []
        # Targets whose send never completes after the hub has received them
        # (a transport that stops draining).
        self.stall_send: set[str] = set()
        # When true, the server never answers the client's close handshake.
        self.ignore_close = False
        # Delays (seconds) for successive RefreshValveArray replies.
        self.refresh_delays: list[float] = []
        # Targets whose send raises after the hub has received them (aiohttp can
        # fail while draining after writing a frame).
        self.fail_send_after_delivery: set[str] = set()
        # Called with the connection after each invocation is handled.
        self.after_call = None

    def connection_factory(self, client: FloLogicClient):
        """Return a FloLogicClient._connection replacement bound to this hub."""
        real_factory = client._connection

        def factory(session: Any, **kwargs: Any) -> FakeConnection:
            template = real_factory(session, **kwargs)
            connection = FakeConnection(
                hub=self,
                event_callback=template._event_callback,
                closed_callback=template._closed_callback,
            )
            self.connections.append(connection)
            return connection

        return factory

    def _logged_in(self, connection: FakeConnection) -> None:
        connection.emit("LoggedIn", self.user)
        connection.emit("ValveSent", dict(self.valve))

    def handle(self, connection: FakeConnection, frame: dict[str, Any]) -> None:
        """React to one invocation frame."""
        target = frame["target"]
        arguments = frame["arguments"]
        self.calls[target] += 1
        if self.after_call is not None:
            asyncio.get_running_loop().call_soon(self.after_call, connection, target)
        if target == "Login":
            asyncio.get_running_loop().call_later(
                self.login_delay, self._logged_in, connection
            )
        elif target == "RefreshValveArray":
            if self.respond_to_refresh:
                delay = self.refresh_delays.pop(0) if self.refresh_delays else 0
                snapshot = [*map(dict, self.extra_valves), dict(self.valve)]
                asyncio.get_running_loop().call_later(
                    delay, connection.emit, "ValveArraySent", snapshot
                )
        elif target == "RequestUserAccesses":
            connection.emit("UserAccessesSent", [{"valveId": self.valve["id"]}])
        elif target == "RequestSchedulerEvents":
            connection.emit("SchedulerEventsSent", [])
        elif target == "RefreshValvesNotificationsHistory":
            connection.emit("NotificationsHistorySent", [{"id": 1}])
        elif target == "RequestStateChange":
            command = arguments[2]
            self.state_changes.append(command)
            self.sent_valves.append(arguments[1])
            if self.send_state_change_result:
                connection.emit("StateChangeResult", True)
            if self.state_change_behavior == "ignore":
                return
            fields = {
                key: value
                for key, value in command.items()
                if key not in ("active", "created", "userId", "valveId")
            }

            def apply() -> None:
                self.valve.update(fields)
                if self.state_change_behavior == "apply":
                    connection.emit("ValveSent", dict(self.valve))

            asyncio.get_running_loop().call_later(self.apply_delay, apply)


class FakeWebSocket:
    """Websocket stand-in for FloLogicConnection, modeled on aiohttp 3.14.

    Frames the client sends go to the fake hub; hub events are queued as TEXT
    messages for the connection's real reader task. As in aiohttp, iteration ends
    (StopAsyncIteration) when the socket is closed by either side, and a
    client-side close() waits for a reader blocked on the socket
    (ClientWebSocketResponse.close feeds WS_CLOSING_MESSAGE and awaits
    _close_wait), so the reader's loop ends normally rather than by cancellation.
    Simplified: here the reader always sees the end before close() returns.
    """

    def __init__(self, connection: FakeConnection) -> None:
        """Initialize the websocket."""
        self._connection = connection
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False
        self._reader_waiting = False
        self._close_wait: asyncio.Future[None] | None = None

    async def send_str(self, data: str) -> None:
        """Deliver a client frame to the hub."""
        if self.closed:
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )
        for raw in data.split(_RECORD_SEPARATOR):
            if raw:
                frame = json.loads(raw)
                self._connection.hub.handle(self._connection, frame)
                if frame["target"] in self._connection.hub.fail_send_after_delivery:
                    raise aiohttp.ClientConnectionResetError("connection reset")
                if frame["target"] in self._connection.hub.stall_send:
                    await asyncio.get_running_loop().create_future()

    def feed(self, frame: dict[str, Any]) -> None:
        """Queue a hub event for the reader."""
        if not self.closed:
            self._incoming.put_nowait(
                SimpleNamespace(
                    type=aiohttp.WSMsgType.TEXT,
                    data=json.dumps(frame) + _RECORD_SEPARATOR,
                )
            )

    async def close(self) -> None:
        """Close from the client side; a waiting reader sees the end first."""
        if self.closed:
            return
        self.closed = True
        if self._reader_waiting:
            self._close_wait = asyncio.get_running_loop().create_future()
            self._incoming.put_nowait(None)
            await self._close_wait
        if self._connection.hub.ignore_close:
            # aiohttp then waits for the server's CLOSE frame (ws_close timeout).
            await asyncio.get_running_loop().create_future()
        else:
            self._incoming.put_nowait(None)

    def drop(self) -> None:
        """Close from the server side."""
        self.closed = True
        self._incoming.put_nowait(None)

    def __aiter__(self) -> FakeWebSocket:
        """Iterate incoming messages."""
        return self

    async def __anext__(self) -> Any:
        """Return the next message, ending when the socket closes."""
        self._reader_waiting = True
        try:
            message = await self._incoming.get()
        finally:
            self._reader_waiting = False
        if message is None:
            if self._close_wait is not None and not self._close_wait.done():
                self._close_wait.set_result(None)
            raise StopAsyncIteration
        return message


class FakeConnection(FloLogicConnection):
    """FloLogicConnection whose transport is the fake hub; its reader is real."""

    def __init__(self, *, hub: FakeHub, event_callback, closed_callback) -> None:
        """Initialize the connection."""
        super().__init__(
            session=None,
            hub_url="https://example.test/signalr",
            headers={},
            event_callback=event_callback,
            closed_callback=closed_callback,
        )
        self.hub = hub

    async def __aenter__(self) -> FakeConnection:
        """Open the fake transport and start the real reader."""
        if self.hub.fail_open:
            raise aiohttp.ClientConnectionError("cannot connect")
        self._ws = FakeWebSocket(self)
        self._reader_task = asyncio.create_task(self._reader())
        return self

    def emit(self, target: str, *arguments: Any) -> None:
        """Deliver a hub event through the websocket."""
        if self._ws is not None:
            self._ws.feed({"type": 1, "target": target, "arguments": list(arguments)})

    def drop(self) -> None:
        """Simulate the server closing the websocket."""
        assert self._ws is not None
        self._ws.drop()


def make_hub_client(hub: FakeHub, *, keep_session_alive: bool = True):
    """Build a client wired to the fake hub."""
    client = FloLogicClient(
        email="user@example.com",
        password="secret",
        hub_url="https://example.test",
        device_name="test",
        device_code="code",
        device_token="token",
        session_factory=lambda: None,
        keep_session_alive=keep_session_alive,
    )
    client._connection = hub.connection_factory(client)
    return client
