"""Config flow for the PSE&G Energy integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import math
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    AUTH_TYPE_COOKIE,
    AUTH_TYPE_MYMETER,
    AUTH_TYPE_OKTA,
    CONF_AUTH_SERVER_URL,
    CONF_AUTH_TYPE,
    CONF_COOKIE,
    CONF_ELECTRIC_METERS,
    CONF_ELECTRIC_METER_NEXT_SLOT,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_ELECTRIC_RATE,
    CONF_GAS_METERS,
    CONF_GAS_METER_HISTORY_END,
    CONF_GAS_METER_NEXT_SLOT,
    CONF_GAS_METER_SLOTS,
    CONF_GAS_MONTHLY_CHARGE,
    CONF_GAS_RATE,
    CONF_KEEP_ALIVE,
    CONF_METER,
    CONF_MFA_CODE,
    CONF_MFA_METHOD,
    CONF_PASSWORD,
    CONF_PORTAL_URL,
    CONF_USERNAME,
    DEFAULT_AUTH_SERVER_URL,
    DEFAULT_ELECTRIC_RATE,
    DEFAULT_MFA_METHOD,
    DEFAULT_PORTAL_URL,
    DOMAIN,
    MFA_METHOD_EMAIL,
    MFA_METHOD_SMS,
    PORTALS,
    PORTAL_SERVICE_TYPES,
    SUBENTRY_TYPE_ELECTRIC_METER,
    SUBENTRY_TYPE_GAS_METER,
)
from .coordinator import (
    _unpack_gas_fetch,
    async_delete_electric_meter_issues,
    async_delete_gas_meter_issues,
    async_get_last_gas_period_end,
    keep_alive_enabled,
)
from .meters import (
    allocate_meter_slot,
    extract_electric_meters,
    extract_gas_meters,
    filter_electric_series_names,
    match_meter_series,
    meter_title,
    move_meter_slot,
    update_gas_meter_history_end,
)
from .pseg_client import PsegAuthError, PsegClient, PsegConnectionError
from .util import (
    get_portal_url,
    get_valid_auth_server_url,
    is_valid_auth_server_url,
    sanitize_url_for_logging,
)

_LOGGER = logging.getLogger(__name__)


class PsegConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a multi-step guided config flow for PSE&G Energy."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._user_input: Dict[str, Any] = {}
        self._reauth_entry: Optional[config_entries.ConfigEntry] = None
        self._portal_url = DEFAULT_PORTAL_URL
        self._pending_entry_title: str = ""
        self._pending_entry_data: dict[str, Any] = {}
        self._discovered_electric_meters: list[dict[str, Any]] = []
        self._active_electric_meters: list[dict[str, Any]] = []
        self._auto_pick_meter_id: str | None = None
        self._discovered_gas_meters: list[dict[str, Any]] = []
        self._active_gas_meters: list[dict[str, Any]] = []
        self._auto_pick_gas_meter_id: str | None = None
        self._pending_electric_data: dict[str, Any] = {}
        self._pending_electric_subentries: list[config_entries.ConfigSubentryData] = []

    @property
    def _cookie_only(self) -> bool:
        """Whether the portal supports only manual cookies.

        Okta is PSE&G New Jersey's sign-in, and the companion add-on signs in to
        the NJ portal only, so every other portal starts with a browser cookie.
        """
        return self._portal_url != DEFAULT_PORTAL_URL

    @property
    def _portal_placeholders(self) -> Dict[str, str]:
        """Placeholders for cookie steps that name the portal to sign in to."""
        return {"portal_host": urlparse(self._portal_url).hostname or self._portal_url}

    async def _async_detect_auth_server(self) -> Optional[str]:
        """Probe candidate URLs to detect if the companion auth add-on is running."""
        cached = self.context.get("auth_url")
        if not cached and self._reauth_entry:
            cached = get_valid_auth_server_url(
                self._reauth_entry.options,
                self._reauth_entry.data,
                None,
            )

        candidate_urls = []
        if cached:
            candidate_urls.append(cached)
        for url in [DEFAULT_AUTH_SERVER_URL, "http://localhost:8000"]:
            if url not in candidate_urls:
                candidate_urls.append(url)

        session = async_get_clientsession(self.hass)
        for base_url in candidate_urls:
            if not is_valid_auth_server_url(base_url):
                continue
            try:
                async with session.get(
                    f"{base_url}/health",
                    timeout=aiohttp.ClientTimeout(total=1.5),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status") == "healthy":
                            self.context["auth_url"] = base_url
                            return base_url
            except Exception:
                continue

        return None

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Step 1: Choose the MyMeter portal."""
        if user_input is not None:
            self._portal_url = user_input[CONF_PORTAL_URL]
            if self._cookie_only:
                return await self.async_step_cookie()
            return await self.async_step_auth_method()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_PORTAL_URL, default=DEFAULT_PORTAL_URL): vol.In(PORTALS)}
            ),
        )

    async def async_step_auth_method(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Step 2: Choose connection method."""
        working_url = await self._async_detect_auth_server()
        if working_url:
            menu_options = [
                "automated_mymeter",
                "cookie_mymeter",
                "automated_okta",
                "cookie_okta",
            ]
            addon_status = (
                "✨ **Companion Add-on Active**: We recommend **Automated Sign-In: Direct MyMeter** "
                "for hands-off automated background session renewal with zero 2FA prompts.\n\n"
            )
        else:
            menu_options = ["cookie_mymeter", "cookie_okta"]
            addon_status = (
                "ℹ️ **Recommended Method**: For automated background renewal without 2FA, install the "
                "[PSE&G Auth Companion Add-on](https://github.com/sidprax/ha-pseg-auth-addon) to enable **Automated Sign-In**.\n\n"
                "If you prefer not running the companion add-on, you can connect using a manual **Browser Cookie** below (requires periodic re-entry).\n\n"
            )

        return self.async_show_menu(
            step_id="auth_method",
            menu_options=menu_options,
            description_placeholders={"addon_status": addon_status},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> FlowResult:
        """Handle reauthorization request from Home Assistant."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        self._portal_url = get_portal_url(self._reauth_entry.data)
        if self._cookie_only:
            return await self.async_step_cookie()
        working_url = await self._async_detect_auth_server()
        if working_url:
            menu_options = [
                "automated_mymeter",
                "reauth_confirm",
                "cookie_mymeter",
                "cookie_okta",
            ]
            addon_status = ""
        else:
            menu_options = ["cookie_mymeter", "cookie_okta"]
            addon_status = (
                "⚠️ **PSE&G Auth Companion Add-on Not Detected**\n\n"
                "Automated re-authentication is disabled because the companion add-on is not running. "
                "Update your session using a **Browser Cookie** below, or start the companion add-on.\n\n"
            )

        return self.async_show_menu(
            step_id="reauth",
            menu_options=menu_options,
            description_placeholders={"addon_status": addon_status},
        )

    async def async_step_reconfigure(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Handle a reconfiguration flow initialized by the user."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        self._portal_url = get_portal_url(self._reauth_entry.data)
        if self._cookie_only:
            return await self.async_step_cookie()
        working_url = await self._async_detect_auth_server()
        if working_url:
            menu_options = [
                "automated_mymeter",
                "cookie_mymeter",
                "automated_okta",
                "cookie_okta",
            ]
            addon_status = (
                "✨ **Companion Add-on Active**: We recommend **Automated Sign-In: Direct MyMeter** "
                "for hands-off automated renewal without 2FA or OTP prompts.\n\n"
            )
        else:
            menu_options = ["cookie_mymeter", "cookie_okta"]
            addon_status = (
                "⚠️ **PSE&G Auth Companion Add-on Not Detected**\n\n"
                "For hands-off automated renewal without 2FA, start the companion add-on under Settings > Add-ons. "
                "Alternatively, you can update your connection using a manual **Browser Cookie** below.\n\n"
            )

        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=menu_options,
            description_placeholders={"addon_status": addon_status},
        )

    async def async_step_reauth_confirm(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Confirm reauth credentials and trigger sign-in."""
        errors: Dict[str, str] = {}
        existing_data = self._reauth_entry.data if self._reauth_entry else {}
        existing_options = self._reauth_entry.options if self._reauth_entry else {}
        default_username = existing_data.get(CONF_USERNAME, "")
        default_mfa = existing_data.get(CONF_MFA_METHOD, DEFAULT_MFA_METHOD)

        if user_input is not None:
            username = user_input.get(CONF_USERNAME, default_username).strip()
            password = user_input.get(CONF_PASSWORD, "").strip()
            mfa_method = user_input.get(CONF_MFA_METHOD, default_mfa)
            auth_url = get_valid_auth_server_url(
                existing_options,
                existing_data,
                DEFAULT_AUTH_SERVER_URL,
            )

            if not username or not password:
                errors["base"] = "missing_credentials"
            else:
                candidate_urls = [auth_url]
                if "127.0.0.1" in auth_url and "http://localhost:8000" not in candidate_urls:
                    candidate_urls.append("http://localhost:8000")
                elif "localhost" in auth_url and "http://127.0.0.1:8000" not in candidate_urls:
                    candidate_urls.append("http://127.0.0.1:8000")

                connected = False
                session = async_get_clientsession(self.hass)
                auth_result = None
                for target_url in candidate_urls:
                    if not is_valid_auth_server_url(target_url):
                        continue
                    try:
                        async with session.post(
                            f"{target_url}/login",
                            json={
                                "username": username,
                                "password": password,
                                "mfa_method": mfa_method,
                                "dispatch_mfa": True,
                            },
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=90),
                        ) as resp:
                            connected = True
                            self.context["auth_url"] = target_url
                            self.context["username"] = username
                            self.context["password"] = password
                            if resp.status == 200:
                                res_json = await resp.json()
                                if res_json.get("success") and res_json.get("cookies"):
                                    auth_result = ("success", res_json["cookies"], target_url)
                                    break
                                elif res_json.get("mfa_required"):
                                    auth_result = ("mfa", None, target_url)
                                    break
                                else:
                                    _LOGGER.error("Auth helper failed: %s", res_json.get("error", "authentication failed"))
                                    errors["base"] = "invalid_auth"
                                    break
                            elif 300 <= resp.status < 400:
                                _LOGGER.warning(
                                    "Auth helper at %s returned redirect HTTP %s; companion endpoint must not redirect",
                                    sanitize_url_for_logging(target_url),
                                    resp.status,
                                )
                                errors["base"] = "auth_server_redirect"
                                break
                            else:
                                try:
                                    res_json = await resp.json()
                                except Exception:
                                    res_json = {}
                                if resp.status == 403 or res_json.get("recaptcha_blocked"):
                                    errors["base"] = "recaptcha_blocked"
                                elif resp.status == 500:
                                    _LOGGER.error("Auth helper returned 500: %s", res_json.get("error", "server error"))
                                    errors["base"] = "auth_server_error"
                                else:
                                    errors["base"] = "invalid_auth"
                                break
                    except aiohttp.ClientConnectorError:
                        _LOGGER.debug("Could not reach auth server at %s", sanitize_url_for_logging(target_url))
                        continue
                    except Exception as err:
                        _LOGGER.exception("Reauth attempt to %s failed: %s", sanitize_url_for_logging(target_url), err)
                        errors["base"] = "unknown"
                        break

                if auth_result:
                    action, cookies, target_url = auth_result
                    if action == "success":
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data={
                                **self._reauth_entry.data,
                                CONF_COOKIE: cookies,
                                CONF_USERNAME: username,
                                CONF_PASSWORD: password,
                                CONF_AUTH_SERVER_URL: target_url,
                            },
                        )
                    elif action == "mfa":
                        return await self.async_step_mfa()

                if not connected and not errors:
                    errors["base"] = "auth_server_unavailable"

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=default_username): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(CONF_MFA_METHOD, default=default_mfa): vol.In(
                    [MFA_METHOD_SMS, MFA_METHOD_EMAIL]
                ),
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"username": default_username},
        )

    async def async_step_automated_mymeter(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Automated direct sign-in via MyMeter invited account (zero 2FA)."""
        errors: Dict[str, str] = {}
        auth_url = self.context.get("auth_url") or DEFAULT_AUTH_SERVER_URL
        if not is_valid_auth_server_url(auth_url):
            auth_url = DEFAULT_AUTH_SERVER_URL

        if user_input is not None:
            username = user_input.get(CONF_USERNAME, "").strip()
            password = user_input.get(CONF_PASSWORD, "").strip()

            if not username or not password:
                errors["base"] = "missing_credentials"
            else:
                candidate_urls = [auth_url]
                if "127.0.0.1" in auth_url and "http://localhost:8000" not in candidate_urls:
                    candidate_urls.append("http://localhost:8000")
                elif "localhost" in auth_url and "http://127.0.0.1:8000" not in candidate_urls:
                    candidate_urls.append("http://127.0.0.1:8000")

                connected = False
                session = async_get_clientsession(self.hass)
                cookies = None
                for target_url in candidate_urls:
                    if not is_valid_auth_server_url(target_url):
                        continue
                    try:
                        async with session.post(
                            f"{target_url}/login",
                            json={
                                "username": username,
                                "password": password,
                                "auth_type": AUTH_TYPE_MYMETER,
                                "dispatch_mfa": False,
                            },
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=90),
                        ) as resp:
                            connected = True
                            self.context["auth_url"] = target_url
                            self.context["username"] = username
                            self.context["password"] = password
                            if resp.status == 200:
                                res_json = await resp.json()
                                if res_json.get("success") and res_json.get("cookies"):
                                    cookies = res_json["cookies"]
                                    auth_url = target_url
                                    break
                                else:
                                    errors["base"] = "invalid_auth"
                                    break
                            elif 300 <= resp.status < 400:
                                _LOGGER.warning(
                                    "Auth helper at %s returned redirect HTTP %s; companion endpoint must not redirect",
                                    sanitize_url_for_logging(target_url),
                                    resp.status,
                                )
                                errors["base"] = "auth_server_redirect"
                                break
                            else:
                                try:
                                    res_json = await resp.json()
                                except Exception:
                                    res_json = {}
                                if resp.status == 403 or res_json.get("recaptcha_blocked"):
                                    errors["base"] = "recaptcha_blocked"
                                elif resp.status == 500:
                                    errors["base"] = "auth_server_error"
                                else:
                                    errors["base"] = "invalid_auth"
                                break
                    except aiohttp.ClientConnectorError:
                        _LOGGER.debug("Could not reach auth server at %s", sanitize_url_for_logging(target_url))
                        continue
                    except Exception as err:
                        _LOGGER.exception("MyMeter login error via %s: %s", sanitize_url_for_logging(target_url), err)
                        errors["base"] = "unknown"
                        break

                if cookies:
                    if getattr(self, "_reauth_entry", None):
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data={
                                **self._reauth_entry.data,
                                CONF_COOKIE: cookies,
                                CONF_USERNAME: username,
                                CONF_PASSWORD: password,
                                CONF_AUTH_SERVER_URL: auth_url,
                                CONF_AUTH_TYPE: AUTH_TYPE_MYMETER,
                            },
                        )
                    await self.async_set_unique_id(username.lower())
                    self._abort_if_unique_id_configured()
                    return await self._async_finish_or_select_meters(
                        title=f"PSE&G ({username})",
                        data={
                            CONF_COOKIE: cookies,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                            CONF_AUTH_SERVER_URL: auth_url,
                            CONF_AUTH_TYPE: AUTH_TYPE_MYMETER,
                            CONF_PORTAL_URL: self._portal_url,
                        },
                    )

                if not connected and not errors:
                    errors["base"] = "auth_server_unavailable"

        reauth_entry = getattr(self, "_reauth_entry", None)
        default_username = reauth_entry.data.get(CONF_USERNAME, "") if reauth_entry else ""
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=default_username): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="automated_mymeter",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_automated_okta(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Step 2a: Automated sign-in via primary PSE&G Okta SSO."""
        errors: Dict[str, str] = {}
        auth_url = self.context.get("auth_url") or DEFAULT_AUTH_SERVER_URL
        if not is_valid_auth_server_url(auth_url):
            auth_url = DEFAULT_AUTH_SERVER_URL

        if user_input is not None:
            username = user_input.get(CONF_USERNAME, "").strip()
            password = user_input.get(CONF_PASSWORD, "").strip()
            mfa_method = user_input.get(CONF_MFA_METHOD, DEFAULT_MFA_METHOD)

            if not username or not password:
                errors["base"] = "missing_credentials"
            else:
                candidate_urls = [auth_url]
                if "127.0.0.1" in auth_url and "http://localhost:8000" not in candidate_urls:
                    candidate_urls.append("http://localhost:8000")
                elif "localhost" in auth_url and "http://127.0.0.1:8000" not in candidate_urls:
                    candidate_urls.append("http://127.0.0.1:8000")

                connected = False
                session = async_get_clientsession(self.hass)
                auth_result = None
                for target_url in candidate_urls:
                    if not is_valid_auth_server_url(target_url):
                        continue
                    try:
                        async with session.post(
                            f"{target_url}/login",
                            json={
                                "username": username,
                                "password": password,
                                "auth_type": AUTH_TYPE_OKTA,
                                "mfa_method": mfa_method,
                                "dispatch_mfa": True,
                            },
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=90),
                        ) as resp:
                            connected = True
                            self.context["auth_url"] = target_url
                            self.context["username"] = username
                            self.context["password"] = password
                            self.context["auth_type"] = AUTH_TYPE_OKTA
                            if resp.status == 200:
                                res_json = await resp.json()
                                if res_json.get("success") and res_json.get("cookies"):
                                    auth_result = ("success", res_json["cookies"], target_url)
                                    break
                                elif res_json.get("mfa_required"):
                                    auth_result = ("mfa", None, target_url)
                                    break
                                else:
                                    _LOGGER.error("Auth helper failed: %s", res_json.get("error", "invalid authentication"))
                                    errors["base"] = "invalid_auth"
                                    break
                            elif 300 <= resp.status < 400:
                                _LOGGER.warning(
                                    "Auth helper at %s returned redirect HTTP %s; companion endpoint must not redirect",
                                    sanitize_url_for_logging(target_url),
                                    resp.status,
                                )
                                errors["base"] = "auth_server_redirect"
                                break
                            else:
                                try:
                                    res_json = await resp.json()
                                except Exception:
                                    res_json = {}
                                if resp.status == 403 or res_json.get("recaptcha_blocked"):
                                    errors["base"] = "recaptcha_blocked"
                                elif resp.status == 500:
                                    _LOGGER.error("Auth helper returned 500: %s", res_json.get("error", "server error"))
                                    errors["base"] = "auth_server_error"
                                else:
                                    _LOGGER.error("Auth helper returned HTTP %s", resp.status)
                                    errors["base"] = "invalid_auth"
                                break
                    except aiohttp.ClientConnectorError:
                        _LOGGER.debug("Could not reach auth server at %s", sanitize_url_for_logging(target_url))
                        continue
                    except Exception as err:
                        _LOGGER.exception("Error calling auth server at %s: %s", sanitize_url_for_logging(target_url), err)
                        errors["base"] = "unknown"
                        break

                if auth_result:
                    action, cookies, target_url = auth_result
                    if action == "success":
                        if getattr(self, "_reauth_entry", None):
                            return self.async_update_reload_and_abort(
                                self._reauth_entry,
                                data={
                                    **self._reauth_entry.data,
                                    CONF_COOKIE: cookies,
                                    CONF_USERNAME: username,
                                    CONF_PASSWORD: password,
                                    CONF_AUTH_SERVER_URL: target_url,
                                    CONF_AUTH_TYPE: AUTH_TYPE_OKTA,
                                },
                            )
                        await self.async_set_unique_id(username.lower())
                        self._abort_if_unique_id_configured()
                        return await self._async_finish_or_select_meters(
                            title=f"PSE&G ({username})",
                            data={
                                CONF_COOKIE: cookies,
                                CONF_USERNAME: username,
                                CONF_PASSWORD: password,
                                CONF_AUTH_SERVER_URL: target_url,
                                CONF_AUTH_TYPE: AUTH_TYPE_OKTA,
                                CONF_PORTAL_URL: self._portal_url,
                            },
                        )
                    elif action == "mfa":
                        return await self.async_step_mfa()

                if not connected and not errors:
                    errors["base"] = "auth_server_unavailable"

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(CONF_MFA_METHOD, default=DEFAULT_MFA_METHOD): vol.In(
                    [MFA_METHOD_SMS, MFA_METHOD_EMAIL]
                ),
            }
        )

        return self.async_show_form(
            step_id="automated_okta",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_automated(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Alias for backwards compatibility."""
        return await self.async_step_automated_mymeter(user_input)

    async def async_step_mfa(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Step 3: Verification of 6-digit OTP code."""
        errors: Dict[str, str] = {}
        auth_url = self.context.get("auth_url", DEFAULT_AUTH_SERVER_URL)
        if not is_valid_auth_server_url(auth_url):
            auth_url = DEFAULT_AUTH_SERVER_URL
        username = self.context.get("username", "")
        password = self.context.get("password", "")

        if user_input is not None:
            if user_input.get("restart"):
                if getattr(self, "_reauth_entry", None):
                    return await self.async_step_reauth_confirm()
                return await self.async_step_user()

            code = user_input.get(CONF_MFA_CODE, "").strip()
            if not code:
                errors["base"] = "invalid_code"
            else:
                mfa_success = False
                cookies = None
                session = async_get_clientsession(self.hass)
                try:
                    async with session.post(
                        f"{auth_url}/login/mfa",
                        json={"code": code},
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=60),
                    ) as resp:
                        if resp.status == 200:
                            res_json = await resp.json()
                            if res_json.get("success") and res_json.get("cookies"):
                                cookies = res_json["cookies"]
                                mfa_success = True
                            else:
                                errors["base"] = "invalid_code"
                        elif resp.status == 400:
                            _LOGGER.warning("Auth session expired on helper service, restarting sign-in")
                            if getattr(self, "_reauth_entry", None):
                                return await self.async_step_reauth_confirm()
                            return await self.async_step_user()
                        elif 300 <= resp.status < 400:
                            _LOGGER.warning(
                                "MFA endpoint %s returned redirect HTTP %s; companion endpoint must not redirect",
                                sanitize_url_for_logging(auth_url),
                                resp.status,
                            )
                            errors["base"] = "auth_server_redirect"
                        else:
                            errors["base"] = "invalid_code"
                except Exception as err:
                    _LOGGER.exception("MFA verification error: %s", err)
                    errors["base"] = "unknown"

                if mfa_success and cookies:
                    if getattr(self, "_reauth_entry", None):
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data={
                                **self._reauth_entry.data,
                                CONF_COOKIE: cookies,
                                CONF_USERNAME: username or self._reauth_entry.data.get(CONF_USERNAME),
                                CONF_PASSWORD: password or self._reauth_entry.data.get(CONF_PASSWORD),
                                CONF_AUTH_SERVER_URL: auth_url,
                            },
                        )
                    if username:
                        await self.async_set_unique_id(username.lower())
                        self._abort_if_unique_id_configured()
                    return await self._async_finish_or_select_meters(
                        title=f"PSE&G ({username})" if username else "PSE&G Energy",
                        data={
                            CONF_COOKIE: cookies,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                            CONF_AUTH_SERVER_URL: auth_url,
                            CONF_PORTAL_URL: self._portal_url,
                        },
                    )

        schema = vol.Schema(
            {
                vol.Optional(CONF_MFA_CODE, default=""): str,
                vol.Optional("restart", default=False): bool,
            }
        )

        return self.async_show_form(
            step_id="mfa",
            data_schema=schema,
            errors=errors,
        )

    async def _async_validate_and_create_cookie_entry(
        self, cookie: str, step_id: str, auth_type: str = AUTH_TYPE_COOKIE
    ) -> FlowResult:
        """Helper to validate cookie and create or update the config entry."""
        cookie_valid = False
        try:
            client = PsegClient(cookie, portal_url=self._portal_url)
            await self.hass.async_add_executor_job(client.test_connection)
            cookie_valid = True
        except PsegAuthError as err:
            _LOGGER.error("Cookie validation error: %s", err)
            return self.async_show_form(
                step_id=step_id,
                data_schema=vol.Schema({vol.Required(CONF_COOKIE): str}),
                description_placeholders=self._portal_placeholders,
                errors={"base": "invalid_cookie"},
            )
        except PsegConnectionError as err:
            _LOGGER.error("Connection error validating cookie: %s", err)
            return self.async_show_form(
                step_id=step_id,
                data_schema=vol.Schema({vol.Required(CONF_COOKIE): str}),
                description_placeholders=self._portal_placeholders,
                errors={"base": "cannot_connect"},
            )
        except Exception as err:
            _LOGGER.exception("Unexpected error validating cookie: %s", err)
            return self.async_show_form(
                step_id=step_id,
                data_schema=vol.Schema({vol.Required(CONF_COOKIE): str}),
                description_placeholders=self._portal_placeholders,
                errors={"base": "unknown"},
            )

        if cookie_valid:
            if getattr(self, "_reauth_entry", None):
                return self.async_update_reload_and_abort(
                    self._reauth_entry,
                    data={
                        **self._reauth_entry.data,
                        CONF_COOKIE: cookie,
                        CONF_AUTH_TYPE: auth_type,
                    },
                )
            return await self._async_finish_or_select_meters(
                title="PSE&G Energy",
                data={
                    CONF_COOKIE: cookie,
                    CONF_AUTH_TYPE: auth_type,
                    CONF_PORTAL_URL: self._portal_url,
                },
            )

    async def async_step_cookie_mymeter(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Direct persistent browser cookie from MyMeter invited account."""
        errors: Dict[str, str] = {}
        if user_input is not None:
            cookie = user_input.get(CONF_COOKIE, "").strip()
            if not cookie:
                errors["base"] = "missing_credentials"
            else:
                return await self._async_validate_and_create_cookie_entry(
                    cookie, step_id="cookie_mymeter", auth_type=AUTH_TYPE_COOKIE
                )

        schema = vol.Schema({vol.Required(CONF_COOKIE): str})
        return self.async_show_form(
            step_id="cookie_mymeter",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_cookie_okta(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Session browser cookie from primary PSE&G account."""
        errors: Dict[str, str] = {}
        if user_input is not None:
            cookie = user_input.get(CONF_COOKIE, "").strip()
            if not cookie:
                errors["base"] = "missing_credentials"
            else:
                return await self._async_validate_and_create_cookie_entry(
                    cookie, step_id="cookie_okta", auth_type=AUTH_TYPE_COOKIE
                )

        schema = vol.Schema({vol.Required(CONF_COOKIE): str})
        return self.async_show_form(
            step_id="cookie_okta",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_cookie(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Browser cookie from any sign-in to the selected portal."""
        errors: Dict[str, str] = {}
        if user_input is not None:
            cookie = user_input.get(CONF_COOKIE, "").strip()
            if not cookie:
                errors["base"] = "missing_credentials"
            else:
                return await self._async_validate_and_create_cookie_entry(
                    cookie, step_id="cookie", auth_type=AUTH_TYPE_COOKIE
                )

        schema = vol.Schema({vol.Required(CONF_COOKIE): str})
        return self.async_show_form(
            step_id="cookie",
            data_schema=schema,
            errors=errors,
            description_placeholders=self._portal_placeholders,
        )

    @staticmethod
    def _build_setup_meter_selection(
        selected_ids: list[str],
        active_by_id: Mapping[str, Mapping[str, Any]],
        all_meters: list[dict[str, Any]],
        auto_pick_id: str | None,
        *,
        subentry_type: str,
        slots_key: str,
        next_slot_key: str,
    ) -> tuple[dict[str, Any], list[config_entries.ConfigSubentryData]]:
        """Assign slots (auto pick first when selected) and build subentry payloads."""
        ordered_ids: list[str] = []
        if auto_pick_id in selected_ids:
            ordered_ids.append(auto_pick_id)
        for mid in selected_ids:
            if mid not in ordered_ids:
                ordered_ids.append(mid)

        slots = {mid: slot for slot, mid in enumerate(ordered_ids, start=1)}
        next_slot = len(ordered_ids) + 1
        subentries: list[config_entries.ConfigSubentryData] = [
            {
                "data": {
                    "internal_id": mid,
                    "meter_number": active_by_id[mid]["meter_number"],
                    "rate_code": active_by_id[mid].get("rate_code"),
                    "slot": slot,
                },
                "subentry_type": subentry_type,
                "title": meter_title(active_by_id[mid], all_meters),
                "unique_id": mid,
            }
            for mid, slot in slots.items()
        ]
        return {slots_key: slots, next_slot_key: next_slot}, subentries

    async def _async_finish_or_select_meters(
        self, title: str, data: dict[str, Any]
    ) -> FlowResult:
        """Discover electric and gas meters after sign-in and prompt if 2+ are active."""
        entry_data = dict(data)
        self._pending_entry_title = title
        self._pending_entry_data = entry_data
        self._discovered_electric_meters = []
        self._active_electric_meters = []
        self._auto_pick_meter_id = None
        self._discovered_gas_meters = []
        self._active_gas_meters = []
        self._auto_pick_gas_meter_id = None
        self._pending_electric_data = {}
        self._pending_electric_subentries = []

        try:
            client = PsegClient(entry_data[CONF_COOKIE], portal_url=self._portal_url)
            services = await self.hass.async_add_executor_job(client.discover_services)
            if client.cookie:
                entry_data[CONF_COOKIE] = client.cookie
                self._pending_entry_data[CONF_COOKIE] = client.cookie
            all_electric = extract_electric_meters(services or [])
            active_electric = [m for m in all_electric if m.get("active", True)]
            all_gas = extract_gas_meters(services or [])
            active_gas = [m for m in all_gas if m.get("active", True)]
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Meter discovery during setup failed; falling back to automatic migration: %s",
                err,
            )
            return self.async_create_entry(title=title, data=entry_data)

        if len(active_electric) < 2 and len(active_gas) < 2:
            return self.async_create_entry(title=title, data=entry_data)

        if len(active_electric) >= 2:
            auto_pick_id: str | None = None
            try:
                chart_data = await self.hass.async_add_executor_job(
                    client.fetch_energy_data, 14
                )
                if client.cookie:
                    entry_data[CONF_COOKIE] = client.cookie
                    self._pending_entry_data[CONF_COOKIE] = client.cookie
                selected_name = (
                    chart_data.get("meter") if isinstance(chart_data, Mapping) else None
                )
                series_map = (
                    chart_data.get("meter_series_data")
                    if isinstance(chart_data, Mapping)
                    else None
                )
                if isinstance(selected_name, str) and isinstance(series_map, Mapping):
                    series_names = filter_electric_series_names(series_map.keys())
                    matches = match_meter_series(all_electric, series_names)
                    matched_active = [
                        m["internal_id"]
                        for m in active_electric
                        if matches.get(m["internal_id"]) == selected_name
                    ]
                    if len(matched_active) == 1:
                        auto_pick_id = matched_active[0]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Could not determine default electric meter during setup: %s", err
                )

            if auto_pick_id is None:
                auto_pick_id = active_electric[0]["internal_id"]

            self._discovered_electric_meters = all_electric
            self._active_electric_meters = active_electric
            self._auto_pick_meter_id = auto_pick_id

        if len(active_gas) >= 2:
            auto_pick_gas_id: str | None = None
            try:
                fetched_gas = await self.hass.async_add_executor_job(
                    client.fetch_gas_data, 13, True
                )
                if client.cookie:
                    entry_data[CONF_COOKIE] = client.cookie
                    self._pending_entry_data[CONF_COOKIE] = client.cookie
                selected_records, gas_series_map = _unpack_gas_fetch(fetched_gas)
                selected_gas_name = (
                    selected_records[-1].get("meter") if selected_records else None
                )
                if isinstance(selected_gas_name, str) and gas_series_map:
                    gas_matches = match_meter_series(
                        all_gas, list(gas_series_map.keys())
                    )
                    matched_active_gas = [
                        m["internal_id"]
                        for m in active_gas
                        if gas_matches.get(m["internal_id"]) == selected_gas_name
                    ]
                    if len(matched_active_gas) == 1:
                        auto_pick_gas_id = matched_active_gas[0]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Could not determine default gas meter during setup: %s", err
                )

            if auto_pick_gas_id is None:
                auto_pick_gas_id = active_gas[0]["internal_id"]

            self._discovered_gas_meters = all_gas
            self._active_gas_meters = active_gas
            self._auto_pick_gas_meter_id = auto_pick_gas_id

        if len(active_electric) >= 2:
            return await self.async_step_select_meters()
        return await self.async_step_select_gas_meters()

    async def async_step_select_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which active electric meters to import on an account with multiple meters."""
        errors: dict[str, str] = {}
        active_by_id = {m["internal_id"]: m for m in self._active_electric_meters}

        if user_input is not None:
            raw_selected = user_input.get(CONF_ELECTRIC_METERS) or []
            selected_ids: list[str] = []
            for mid in raw_selected:
                if mid in active_by_id and mid not in selected_ids:
                    selected_ids.append(mid)

            if not selected_ids:
                errors["base"] = "no_meter_selected"
            else:
                slots_data, subentries = self._build_setup_meter_selection(
                    selected_ids,
                    active_by_id,
                    self._discovered_electric_meters,
                    self._auto_pick_meter_id,
                    subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
                    slots_key=CONF_ELECTRIC_METER_SLOTS,
                    next_slot_key=CONF_ELECTRIC_METER_NEXT_SLOT,
                )
                if len(self._active_gas_meters) >= 2:
                    self._pending_electric_data = slots_data
                    self._pending_electric_subentries = subentries
                    return await self.async_step_select_gas_meters()
                entry_data = {**self._pending_entry_data, **slots_data}
                return self.async_create_entry(
                    title=self._pending_entry_title,
                    data=entry_data,
                    subentries=subentries,
                )

        options = [
            selector.SelectOptionDict(
                value=meter["internal_id"],
                label=meter_title(meter, self._discovered_electric_meters),
            )
            for meter in self._active_electric_meters
        ]
        default_selection = [self._auto_pick_meter_id] if self._auto_pick_meter_id else []
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ELECTRIC_METERS, default=default_selection
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="select_meters",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_select_gas_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which active gas meters to import on an account with multiple gas meters."""
        errors: dict[str, str] = {}
        active_by_id = {m["internal_id"]: m for m in self._active_gas_meters}

        if user_input is not None:
            raw_selected = user_input.get(CONF_GAS_METERS) or []
            selected_ids: list[str] = []
            for mid in raw_selected:
                if mid in active_by_id and mid not in selected_ids:
                    selected_ids.append(mid)

            if not selected_ids:
                errors["base"] = "no_gas_meter_selected"
            else:
                gas_slots_data, gas_subentries = self._build_setup_meter_selection(
                    selected_ids,
                    active_by_id,
                    self._discovered_gas_meters,
                    self._auto_pick_gas_meter_id,
                    subentry_type=SUBENTRY_TYPE_GAS_METER,
                    slots_key=CONF_GAS_METER_SLOTS,
                    next_slot_key=CONF_GAS_METER_NEXT_SLOT,
                )
                entry_data = {
                    **self._pending_entry_data,
                    **self._pending_electric_data,
                    **gas_slots_data,
                }
                subentries = [*self._pending_electric_subentries, *gas_subentries]
                return self.async_create_entry(
                    title=self._pending_entry_title,
                    data=entry_data,
                    subentries=subentries,
                )

        options = [
            selector.SelectOptionDict(
                value=meter["internal_id"],
                label=meter_title(meter, self._discovered_gas_meters),
            )
            for meter in self._active_gas_meters
        ]
        default_selection = (
            [self._auto_pick_gas_meter_id] if self._auto_pick_gas_meter_id else []
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_GAS_METERS, default=default_selection
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="select_gas_meters",
            data_schema=schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return PsegOptionsFlowHandler()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Return subentries supported by this handler."""
        supported: dict[str, type[config_entries.ConfigSubentryFlow]] = {
            SUBENTRY_TYPE_ELECTRIC_METER: ElectricMeterSubentryFlow,
        }
        data = getattr(config_entry, "data", None)
        raw_subentries = getattr(config_entry, "subentries", None)
        has_gas_subentry = isinstance(raw_subentries, Mapping) and any(
            getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_GAS_METER
            for sub in raw_subentries.values()
        )
        if has_gas_subentry or (
            isinstance(data, Mapping)
            and (
                CONF_GAS_METER_SLOTS in data
                or get_portal_url(data) in PORTAL_SERVICE_TYPES
            )
        ):
            supported[SUBENTRY_TYPE_GAS_METER] = GasMeterSubentryFlow
        return supported


class _BaseMeterSubentryFlow(config_entries.ConfigSubentryFlow):
    """Shared flow for adding and reconfiguring electric or gas meter subentries."""

    _subentry_type: str
    _slots_key: str
    _next_slot_key: str

    def _get_discovered_meters(self, coordinator: Any) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def _async_refresh_discovered_meters(
        self, coordinator: Any
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _delete_issues(self, entry_id: str, subentry_id: str) -> None:
        raise NotImplementedError

    def _check_service_abort(
        self, entry: config_entries.ConfigEntry, coordinator: Any
    ) -> str | None:
        return None

    async def _async_prepare_slot_move_data(
        self,
        entry: config_entries.ConfigEntry,
        old_internal_id: str,
        new_internal_id: str,
        slot: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return (extra_entry_data, abort_reason) before moving a slot to new_internal_id."""
        return None, None

    async def _async_get_available_meters(
        self, entry: config_entries.ConfigEntry, *, refresh: bool
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
        """Return (all_meters, available_active_meters, abort_reason).

        refresh reads the meter list from the portal again, so that a meter added
        there since the last start is offered.
        """
        if entry.state is not config_entries.ConfigEntryState.LOADED:
            return [], [], "entry_not_loaded"
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if coordinator is None:
            return [], [], "entry_not_loaded"
        if service_abort := self._check_service_abort(entry, coordinator):
            return [], [], service_abort
        if self._slots_key not in entry.data:
            return [], [], "not_migrated"

        all_meters = self._get_discovered_meters(coordinator)
        # A running backfill can take minutes: Use the known list meanwhile.
        if not all_meters or (refresh and not coordinator.portal_busy):
            all_meters = await self._async_refresh_discovered_meters(coordinator)
        if not all_meters:
            if service_abort := self._check_service_abort(entry, coordinator):
                return [], [], service_abort
            return [], [], "cannot_connect"

        raw_subentries = getattr(entry, "subentries", None)
        used_ids = {
            sub.data["internal_id"]
            for sub in (
                raw_subentries.values() if isinstance(raw_subentries, Mapping) else ()
            )
            if getattr(sub, "subentry_type", None) == self._subentry_type
        }
        available = [
            meter
            for meter in all_meters
            if meter.get("active", True) and meter["internal_id"] not in used_ids
        ]
        if not available:
            return all_meters, [], "no_available_meters"
        return all_meters, available, None

    @staticmethod
    def _build_meter_schema(
        available: list[dict[str, Any]], all_meters: list[dict[str, Any]]
    ) -> vol.Schema:
        """Build a single-select schema for choosing a meter."""
        options = [
            selector.SelectOptionDict(
                value=meter["internal_id"],
                label=meter_title(meter, all_meters),
            )
            for meter in available
        ]
        return vol.Schema(
            {
                vol.Required(CONF_METER): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Add an active meter that does not have a subentry yet."""
        entry = self._get_entry()
        all_meters, available, abort_reason = await self._async_get_available_meters(
            entry, refresh=user_input is None
        )
        if abort_reason:
            return self.async_abort(reason=abort_reason)

        errors: dict[str, str] = {}
        if user_input is not None:
            internal_id = user_input.get(CONF_METER)
            meter = next(
                (m for m in available if m["internal_id"] == internal_id), None
            )
            if meter is None:
                errors["base"] = "invalid_meter"
            else:
                slot, slots, next_slot = allocate_meter_slot(
                    entry.data,
                    internal_id,
                    slots_key=self._slots_key,
                    next_slot_key=self._next_slot_key,
                )
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        self._slots_key: slots,
                        self._next_slot_key: next_slot,
                    },
                )
                return self.async_create_entry(
                    title=meter_title(meter, all_meters),
                    data={
                        "internal_id": internal_id,
                        "meter_number": meter["meter_number"],
                        "rate_code": meter.get("rate_code"),
                        "slot": slot,
                    },
                    unique_id=internal_id,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self._build_meter_schema(available, all_meters),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Point an existing meter subentry at another active, unused meter."""
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        all_meters, available, abort_reason = await self._async_get_available_meters(
            entry, refresh=user_input is None
        )
        if abort_reason:
            return self.async_abort(reason=abort_reason)

        errors: dict[str, str] = {}
        if user_input is not None:
            new_internal_id = user_input.get(CONF_METER)
            new_meter = next(
                (m for m in available if m["internal_id"] == new_internal_id), None
            )
            if new_meter is None:
                errors["base"] = "invalid_meter"
            else:
                old_internal_id = subentry.data["internal_id"]
                slot = int(subentry.data["slot"])
                extra_data, move_abort = await self._async_prepare_slot_move_data(
                    entry, old_internal_id, new_internal_id, slot
                )
                if move_abort:
                    return self.async_abort(reason=move_abort)
                slots, next_slot = move_meter_slot(
                    entry.data,
                    old_internal_id,
                    new_internal_id,
                    slot,
                    slots_key=self._slots_key,
                    next_slot_key=self._next_slot_key,
                )
                new_entry_data = {
                    **entry.data,
                    self._slots_key: slots,
                    self._next_slot_key: next_slot,
                }
                if extra_data:
                    for key, value in extra_data.items():
                        if value:
                            new_entry_data[key] = value
                        else:
                            new_entry_data.pop(key, None)
                self.hass.config_entries.async_update_entry(
                    entry,
                    data=new_entry_data,
                )
                self._delete_issues(entry.entry_id, subentry.subentry_id)
                return self.async_update_and_abort(
                    entry,
                    subentry,
                    data={
                        "internal_id": new_internal_id,
                        "meter_number": new_meter["meter_number"],
                        "rate_code": new_meter.get("rate_code"),
                        "slot": slot,
                    },
                    title=meter_title(new_meter, all_meters),
                    unique_id=new_internal_id,
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._build_meter_schema(available, all_meters),
            description_placeholders={"current_meter": subentry.title},
            errors=errors,
        )


class ElectricMeterSubentryFlow(_BaseMeterSubentryFlow):
    """Handle adding and reconfiguring electric_meter config subentries."""

    _subentry_type = SUBENTRY_TYPE_ELECTRIC_METER
    _slots_key = CONF_ELECTRIC_METER_SLOTS
    _next_slot_key = CONF_ELECTRIC_METER_NEXT_SLOT

    def _get_discovered_meters(self, coordinator: Any) -> list[dict[str, Any]]:
        return coordinator.discovered_electric_meters

    async def _async_refresh_discovered_meters(
        self, coordinator: Any
    ) -> list[dict[str, Any]]:
        return await coordinator.async_refresh_discovery()

    def _delete_issues(self, entry_id: str, subentry_id: str) -> None:
        async_delete_electric_meter_issues(self.hass, entry_id, subentry_id)


class GasMeterSubentryFlow(_BaseMeterSubentryFlow):
    """Handle adding and reconfiguring gas_meter config subentries."""

    _subentry_type = SUBENTRY_TYPE_GAS_METER
    _slots_key = CONF_GAS_METER_SLOTS
    _next_slot_key = CONF_GAS_METER_NEXT_SLOT

    def _get_discovered_meters(self, coordinator: Any) -> list[dict[str, Any]]:
        return coordinator.discovered_gas_meters

    async def _async_refresh_discovered_meters(
        self, coordinator: Any
    ) -> list[dict[str, Any]]:
        await coordinator.async_refresh_discovery()
        return coordinator.discovered_gas_meters

    def _delete_issues(self, entry_id: str, subentry_id: str) -> None:
        async_delete_gas_meter_issues(self.hass, entry_id, subentry_id)

    async def _async_prepare_slot_move_data(
        self,
        entry: config_entries.ConfigEntry,
        old_internal_id: str,
        new_internal_id: str,
        slot: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Persist the history cutoff for the replacement gas meter before switching."""
        try:
            stored_end = await async_get_last_gas_period_end(self.hass, slot)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not read stored gas statistics for slot %s; aborting reconfigure: %s",
                slot,
                err,
            )
            return None, "cannot_connect"
        history_end = update_gas_meter_history_end(
            entry.data, old_internal_id, new_internal_id, stored_end
        )
        return {CONF_GAS_METER_HISTORY_END: history_end}, None

    def _check_service_abort(
        self, entry: config_entries.ConfigEntry, coordinator: Any
    ) -> str | None:
        if (
            self._slots_key not in entry.data
            and not coordinator.has_gas_service
            and getattr(coordinator, "_discovery_attempted", False)
        ):
            return "no_gas_service"
        if (
            self._slots_key in entry.data
            and not coordinator.has_gas_service
            and bool(getattr(coordinator, "discovered_services", None))
        ):
            return "no_gas_service"
        return None


class PsegOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Handle options flow for PSE&G Energy."""

    async def async_step_init(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Manage the PSE&G options."""
        errors: Dict[str, str] = {}
        if user_input is not None:
            # If user left rate empty or entered <= 0, normalize to None to enable 7-day average
            rate = user_input.get(CONF_ELECTRIC_RATE)
            if rate is not None:
                try:
                    rate_float = float(rate)
                    if not math.isfinite(rate_float) or rate_float <= 0:
                        user_input[CONF_ELECTRIC_RATE] = None
                except (ValueError, TypeError):
                    user_input[CONF_ELECTRIC_RATE] = None

            # If user left gas rate empty or entered <= 0, normalize to None to disable gas cost
            gas_rate = user_input.get(CONF_GAS_RATE)
            if gas_rate is not None:
                try:
                    gas_rate_float = float(gas_rate)
                    if not math.isfinite(gas_rate_float) or gas_rate_float <= 0:
                        user_input[CONF_GAS_RATE] = None
                except (ValueError, TypeError):
                    user_input[CONF_GAS_RATE] = None

            # Normalize optional fixed monthly gas base charge
            gas_monthly = user_input.get(CONF_GAS_MONTHLY_CHARGE)
            if gas_monthly is not None:
                try:
                    gas_monthly_float = float(gas_monthly)
                    if not math.isfinite(gas_monthly_float) or gas_monthly_float <= 0:
                        user_input[CONF_GAS_MONTHLY_CHARGE] = None
                except (ValueError, TypeError):
                    user_input[CONF_GAS_MONTHLY_CHARGE] = None

            # Normalize auth_server_url (allow empty for cookie-only users)
            auth_url = user_input.get(CONF_AUTH_SERVER_URL)
            if auth_url:
                cleaned_url = auth_url.strip()
                if not is_valid_auth_server_url(cleaned_url):
                    errors["base"] = "invalid_auth_server_url"
                else:
                    user_input[CONF_AUTH_SERVER_URL] = cleaned_url
            else:
                user_input[CONF_AUTH_SERVER_URL] = ""

            if not errors:
                return self.async_create_entry(title="", data=user_input)

        current_rate = self.config_entry.options.get(
            CONF_ELECTRIC_RATE,
            self.config_entry.data.get(CONF_ELECTRIC_RATE),
        )
        current_gas_rate = self.config_entry.options.get(
            CONF_GAS_RATE,
            self.config_entry.data.get(CONF_GAS_RATE),
        )
        current_gas_monthly = self.config_entry.options.get(
            CONF_GAS_MONTHLY_CHARGE,
            self.config_entry.data.get(CONF_GAS_MONTHLY_CHARGE),
        )
        current_auth_url = self.config_entry.options.get(
            CONF_AUTH_SERVER_URL,
            self.config_entry.data.get(CONF_AUTH_SERVER_URL, ""),
        )

        schema_dict: Dict[Any, Any] = {}
        if current_rate is not None:
            try:
                rate_val = float(current_rate)
                if math.isfinite(rate_val) and rate_val > 0:
                    schema_dict[vol.Optional(CONF_ELECTRIC_RATE, default=rate_val)] = vol.Coerce(float)
                else:
                    schema_dict[vol.Optional(CONF_ELECTRIC_RATE)] = vol.Coerce(float)
            except (ValueError, TypeError):
                schema_dict[vol.Optional(CONF_ELECTRIC_RATE)] = vol.Coerce(float)
        else:
            schema_dict[vol.Optional(CONF_ELECTRIC_RATE)] = vol.Coerce(float)

        if current_gas_rate is not None:
            try:
                gas_rate_val = float(current_gas_rate)
                if math.isfinite(gas_rate_val) and gas_rate_val > 0:
                    schema_dict[vol.Optional(CONF_GAS_RATE, default=gas_rate_val)] = vol.Coerce(float)
                else:
                    schema_dict[vol.Optional(CONF_GAS_RATE)] = vol.Coerce(float)
            except (ValueError, TypeError):
                schema_dict[vol.Optional(CONF_GAS_RATE)] = vol.Coerce(float)
        else:
            schema_dict[vol.Optional(CONF_GAS_RATE)] = vol.Coerce(float)

        if current_gas_monthly is not None:
            try:
                gas_monthly_val = float(current_gas_monthly)
                if math.isfinite(gas_monthly_val) and gas_monthly_val > 0:
                    schema_dict[vol.Optional(CONF_GAS_MONTHLY_CHARGE, default=gas_monthly_val)] = vol.Coerce(float)
                else:
                    schema_dict[vol.Optional(CONF_GAS_MONTHLY_CHARGE)] = vol.Coerce(float)
            except (ValueError, TypeError):
                schema_dict[vol.Optional(CONF_GAS_MONTHLY_CHARGE)] = vol.Coerce(float)
        else:
            schema_dict[vol.Optional(CONF_GAS_MONTHLY_CHARGE)] = vol.Coerce(float)

        auth_url_val = str(current_auth_url) if current_auth_url else ""
        schema_dict[vol.Optional(CONF_AUTH_SERVER_URL, default=auth_url_val)] = str
        schema_dict[
            vol.Optional(
                CONF_KEEP_ALIVE,
                default=keep_alive_enabled(self.config_entry.data, self.config_entry.options),
            )
        ] = bool

        options_schema = vol.Schema(schema_dict)

        return self.async_show_form(
            step_id="init",
            data_schema=options_schema,
            errors=errors,
        )
