"""Config flow for Nest Talk."""

from collections.abc import Mapping
from typing import Any
import uuid

import probatio

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import ApiError, AuthError, ConnectError, async_create_client
from .auth import GoogleAuth, is_valid_issue_token
from .const import (
    AUTH_COOKIE,
    AUTH_GOOGLE_HOME,
    CONF_AUTH_METHOD,
    CONF_COOKIE,
    CONF_ISSUE_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_SSO_DEVICE_ID,
    DOMAIN,
)

SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

COOKIE_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_ISSUE_TOKEN): SECRET,
        probatio.Required(CONF_COOKIE): SECRET,
    }
)
GOOGLE_HOME_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_REFRESH_TOKEN): SECRET,
        probatio.Optional(CONF_SSO_DEVICE_ID): str,
    }
)


class NestTalkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for a Google sign-in and check that it can see a Nest camera."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose how to sign in."""
        return self.async_show_menu(
            step_id="user", menu_options=[AUTH_COOKIE, AUTH_GOOGLE_HOME]
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Sign in again."""
        return await self.async_step_user()

    async def async_step_cookie(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with the web session of home.nest.com."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_AUTH_METHOD: AUTH_COOKIE,
                CONF_ISSUE_TOKEN: user_input[CONF_ISSUE_TOKEN].strip(),
                CONF_COOKIE: user_input[CONF_COOKIE]
                .strip()
                .removeprefix("Cookie:")
                .removeprefix("cookie:")
                .strip(),
            }
            if not is_valid_issue_token(data[CONF_ISSUE_TOKEN]):
                errors[CONF_ISSUE_TOKEN] = "invalid_issue_token"
            elif "SIDCC=" not in data[CONF_COOKIE] or not data[CONF_COOKIE].isascii():
                errors[CONF_COOKIE] = "invalid_cookie"
            elif result := await self._async_finish(data, errors):
                return result
        return self.async_show_form(
            step_id=AUTH_COOKIE, data_schema=COOKIE_SCHEMA, errors=errors
        )

    async def async_step_google_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with a refresh token of the Google Home app."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_AUTH_METHOD: AUTH_GOOGLE_HOME,
                CONF_REFRESH_TOKEN: user_input[CONF_REFRESH_TOKEN].strip(),
                CONF_SSO_DEVICE_ID: user_input.get(CONF_SSO_DEVICE_ID, "").strip()
                or str(uuid.uuid4()).upper(),
            }
            if result := await self._async_finish(data, errors):
                return result
        return self.async_show_form(
            step_id=AUTH_GOOGLE_HOME, data_schema=GOOGLE_HOME_SCHEMA, errors=errors
        )

    async def _async_finish(
        self, data: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Test the sign-in and store it, or fill errors."""

        def keep_cookie(cookie: str) -> None:
            data[CONF_COOKIE] = cookie

        client = await async_create_client(
            GoogleAuth(async_create_clientsession(self.hass), data, keep_cookie)
        )
        try:
            cameras = await client.async_get_cameras()
        except AuthError:
            errors["base"] = "invalid_auth"
            return None
        except (ApiError, ConnectError):
            errors["base"] = "cannot_connect"
            return None
        finally:
            await client.async_close()
        if not cameras:
            errors["base"] = "no_cameras"
            return None

        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=data
            )
        # The cameras identify the home; two accounts of one home are one entry
        await self.async_set_unique_id(min(camera.google_id for camera in cameras))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Nest Talk", data=data)
