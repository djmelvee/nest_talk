"""Nest Talk: live view with two-way audio for Nest doorbells and cameras."""

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import (
    ApiError,
    AuthError,
    ConnectError,
    GoogleHomeClient,
    NestCamera,
    async_create_client,
)
from .auth import GoogleAuth
from .const import CONF_COOKIE

PLATFORMS = [Platform.CAMERA]


@dataclass
class NestTalkData:
    """Runtime data."""

    client: GoogleHomeClient
    cameras: list[NestCamera]


type NestTalkConfigEntry = ConfigEntry[NestTalkData]


async def async_setup_entry(hass: HomeAssistant, entry: NestTalkConfigEntry) -> bool:
    """Set up from a config entry."""

    @callback
    def store_cookie(cookie: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_COOKIE: cookie}
        )

    # A session of its own: the shared one would keep Google's cookies around
    auth = GoogleAuth(async_create_clientsession(hass), entry.data, store_cookie)
    client = await async_create_client(auth)
    try:
        cameras = await client.async_get_cameras()
    except AuthError as err:
        await client.async_close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except (ApiError, ConnectError) as err:
        await client.async_close()
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = NestTalkData(client, cameras)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NestTalkConfigEntry) -> bool:
    """Unload a config entry."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.client.async_close()
    return unloaded
