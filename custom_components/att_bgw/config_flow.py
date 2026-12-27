"""Config flow: the gateway's address, checked by reading its system info page, and optionally
the Device Access Code, checked by logging in."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .client import AccessCodeRejected, GatewayClient, LoginError
from .const import (
    CONF_ACCESS_CODE,
    CONF_NAT_INTERVAL,
    CONF_REVERSE_DNS,
    CONF_SCAN_INTERVAL,
    CONF_TRACK_NEW,
    DEFAULT_HOST,
    DEFAULT_NAT_INTERVAL,
    DEFAULT_REVERSE_DNS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TRACK_NEW,
    DOMAIN,
    NAT_TIMEOUT,
    TESTED_MODELS,
)
from .coordinator import fetch_sysinfo
from .parser import ParseError, parse_nat

CODE_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class BgwConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check_code(self, host: str, code: str) -> str | None:
        """Log in and read the session table. Returns an error key, or None if it worked."""
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar(unsafe=True)
        )
        try:
            async with asyncio.timeout(NAT_TIMEOUT):  # the same limit as when polling
                page = await GatewayClient(session, host, code).fetch_nat_page()
            parse_nat(page)
        except AccessCodeRejected:
            return "invalid_auth"
        except (LoginError, ParseError):
            return "no_nat"
        except (aiohttp.ClientError, TimeoutError):
            return "cannot_connect"
        finally:
            session.detach()
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reconfiguring = self.source == SOURCE_RECONFIGURE
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            code = user_input.get(CONF_ACCESS_CODE, "").strip()
            data = {CONF_HOST: host} | ({CONF_ACCESS_CODE: code} if code else {})
            try:
                info = await fetch_sysinfo(async_get_clientsession(self.hass), host)
            except (aiohttp.ClientResponseError, ParseError):
                errors["base"] = "not_bgw"  # a web server answered, but not with a BGW status page
            except (aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(info.serial)
                # check which gateway this is before sending it anything derived from the code
                if reconfiguring:
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                else:
                    self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                if code and (error := await self._check_code(host, code)):
                    errors["base"] = error
                elif reconfiguring:  # an empty code field keeps the stored code
                    return self.async_update_reload_and_abort(
                        self._get_reconfigure_entry(), data_updates=data
                    )
                else:
                    title = info.model if info.model in TESTED_MODELS else f"{info.model} (untested model)"
                    return self.async_create_entry(title=title, data=data)
        if user_input is not None:
            default = user_input[CONF_HOST]
        else:
            default = self._get_reconfigure_entry().data[CONF_HOST] if reconfiguring else DEFAULT_HOST
        return self.async_show_form(
            step_id="reconfigure" if reconfiguring else "user",
            data_schema=vol.Schema(
                {vol.Required(CONF_HOST, default=default): str, vol.Optional(CONF_ACCESS_CODE): CODE_SELECTOR}
            ),
            errors=errors,
        )

    async_step_reconfigure = async_step_user

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self._get_reauth_entry()
            host = entry.data[CONF_HOST]
            code = user_input[CONF_ACCESS_CODE].strip()
            try:
                info = await fetch_sysinfo(async_get_clientsession(self.hass), host)
            except (aiohttp.ClientResponseError, ParseError):
                errors["base"] = "not_bgw"
            except (aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                # the stored address could belong to another device by now
                # an open Reconfigure dialog for this gateway must not block this one
                await self.async_set_unique_id(info.serial, raise_on_progress=False)
                self._abort_if_unique_id_mismatch(reason="wrong_device")
                if error := await self._check_code(host, code):
                    errors["base"] = error
                else:
                    return self.async_update_reload_and_abort(entry, data_updates={CONF_ACCESS_CODE: code})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_ACCESS_CODE): CODE_SELECTOR}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlowWithReload:
        return BgwOptionsFlow()


class BgwOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        o = self.config_entry.options
        nat = {}
        if self.config_entry.data.get(CONF_ACCESS_CODE):
            nat[vol.Required(CONF_NAT_INTERVAL, default=o.get(CONF_NAT_INTERVAL, DEFAULT_NAT_INTERVAL))] = (
                vol.All(vol.Coerce(int), vol.Range(min=60, max=3600))
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=o.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)):
                        vol.All(vol.Coerce(int), vol.Range(min=15, max=3600)),
                    vol.Required(CONF_REVERSE_DNS, default=o.get(CONF_REVERSE_DNS, DEFAULT_REVERSE_DNS)): bool,
                    vol.Required(CONF_TRACK_NEW, default=o.get(CONF_TRACK_NEW, DEFAULT_TRACK_NEW)): bool,
                    **nat,
                }
            ),
        )
