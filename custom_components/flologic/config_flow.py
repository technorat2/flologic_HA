"""Config flow for FloLogic."""

from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResult

from .api import FloLogicAccount, FloLogicClient
from .const import (
    CONF_DEVICE_CODE,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TOKEN,
    CONF_HUB_URL,
    CONF_KEEP_SESSION_ALIVE,
    CONF_POLL_INTERVAL,
    CONF_VALVE_ID,
    DEFAULT_HUB_URL,
    DEFAULT_KEEP_SESSION_ALIVE,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MIN_POLL_INTERVAL,
)
from .device_identity import build_device_identity
from .exceptions import FloLogicAuthError, FloLogicError


class FloLogicConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a FloLogic config flow."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> FloLogicOptionsFlow:
        """Create the options flow."""
        return FloLogicOptionsFlow(config_entry)

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict = {}
        self._valves: list[dict] = []

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._data = {
                **user_input,
                **build_device_identity(self.hass),
            }
            client = self._client()
            try:
                self._valves = await client.async_list_valves()
            except FloLogicAuthError:
                errors["base"] = "invalid_auth"
            except FloLogicError:
                errors["base"] = "cannot_connect"
            else:
                if not self._valves:
                    errors["base"] = "no_valves"
                elif len(self._valves) == 1:
                    return await self._async_create(self._valves[0])
                else:
                    return await self.async_step_valve()

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_HUB_URL, default=DEFAULT_HUB_URL): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_valve(self, user_input: dict | None = None) -> FlowResult:
        """Pick one valve when the account has several."""
        if user_input is not None:
            valve = next(
                valve
                for valve in self._valves
                if str(valve["id"]) == user_input[CONF_VALVE_ID]
            )
            return await self._async_create(valve)

        choices = {
            str(valve["id"]): FloLogicAccount(user={}, valve=valve).valve_name
            for valve in self._valves
        }
        return self.async_show_form(
            step_id="valve",
            data_schema=vol.Schema({vol.Required(CONF_VALVE_ID): vol.In(choices)}),
        )

    def _client(self) -> FloLogicClient:
        return FloLogicClient(
            email=self._data[CONF_EMAIL],
            password=self._data[CONF_PASSWORD],
            hub_url=self._data[CONF_HUB_URL],
            device_name=self._data[CONF_DEVICE_NAME],
            device_code=self._data[CONF_DEVICE_CODE],
            device_token=self._data[CONF_DEVICE_TOKEN],
        )

    async def _async_create(self, valve: dict) -> FlowResult:
        """Create the entry for one valve; the valve id is stored and pinned."""
        await self.async_set_unique_id(str(valve["id"]))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=FloLogicAccount(user={}, valve=valve).valve_name,
            data={**self._data, CONF_VALVE_ID: str(valve["id"])},
            options={
                CONF_POLL_INTERVAL: DEFAULT_POLL_INTERVAL,
                CONF_KEEP_SESSION_ALIVE: DEFAULT_KEEP_SESSION_ALIVE,
            },
        )


class FloLogicOptionsFlow(config_entries.OptionsFlow):
    """Handle FloLogic options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the options flow."""
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        """Manage FloLogic options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            poll_interval = user_input[CONF_POLL_INTERVAL]
            if poll_interval < MIN_POLL_INTERVAL:
                errors[CONF_POLL_INTERVAL] = "interval_too_low"
            else:
                return self.async_create_entry(title="", data=user_input)

        options = self._config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_POLL_INTERVAL,
                    default=options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=MIN_POLL_INTERVAL)),
                vol.Required(
                    CONF_KEEP_SESSION_ALIVE,
                    default=options.get(
                        CONF_KEEP_SESSION_ALIVE, DEFAULT_KEEP_SESSION_ALIVE
                    ),
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
        )
