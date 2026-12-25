"""Inicjalizacja integracji Tidal Native Media Source."""
from __future__ import annotations

from datetime import datetime
import logging
import tidalapi

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import (
     CONF_ACCESS_TOKEN,
     CONF_ACCOUNT_NAME,
     CONF_EXPIRY_TIME,
     CONF_REFRESH_TOKEN,
     CONF_TOKEN_TYPE,
     DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


class TidalAccountManager:
    """Klasa utrzymująca sesję OAuth pojedynczego konta Tidal."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.name: str = entry.data.get(CONF_ACCOUNT_NAME, entry.title)
        
        quality = getattr(
            tidalapi.Quality,
            "high_lossless",
            getattr(tidalapi.Quality, "lossless", "LOSSLESS"),
        )
        config = tidalapi.Config(quality=quality)
        self.session = tidalapi.Session(config)

    def _load_or_refresh_sync(self) -> tuple[bool, dict | None]:
        """Synchroniczne ładowanie i ewentualne odświeżenie tokenu OAuth."""
        data = self.entry.data
        expiry = (
            datetime.fromisoformat(data[CONF_EXPIRY_TIME])
            if data.get(CONF_EXPIRY_TIME)
            else None
        )

        # Jeśli sesja już działa i jest ważna, nic nie robimy
        if self.session.check_login():
            return True, None

        loaded = self.session.load_oauth_session(
            data[CONF_TOKEN_TYPE],
            data[CONF_ACCESS_TOKEN],
            data.get(CONF_REFRESH_TOKEN),
            expiry,
        )

        if not loaded and data.get(CONF_REFRESH_TOKEN):
            _LOGGER.debug("Odświeżanie wygasłego tokenu Tidal dla konta %s", self.name)
            if self.session.token_refresh(data[CONF_REFRESH_TOKEN]):
                loaded = True

        if loaded:
            new_expiry = (
                self.session.expiry_time.isoformat()
                if self.session.expiry_time
                else None
            )
            if self.session.access_token != data.get(CONF_ACCESS_TOKEN):
                updated_data = {
                    **data,
                    CONF_ACCESS_TOKEN: self.session.access_token,
                    CONF_REFRESH_TOKEN: self.session.refresh_token or data.get(CONF_REFRESH_TOKEN),
                    CONF_EXPIRY_TIME: new_expiry,
                }
                return True, updated_data

        return loaded, None

    async def async_ensure_logged_in(self) -> tidalapi.Session:
        """Upewnia się, że sesja jest aktywna przed wykonaniem zapytania API."""
        ok, updated_data = await self.hass.async_add_executor_job(
            self._load_or_refresh_sync
        )
        if updated_data:
            self.hass.config_entries.async_update_entry(
                self.entry, data=updated_data
            )
        if not ok:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="auth_expired",
                translation_placeholders={"name": self.name},
            )
        return self.session


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Rejestruje usługi tidal_source oraz patch encji od razu po starcie HA.

    Wcześniej robiła to wyłącznie platforma media_source (async_get_media_source),
    więc usługi pojawiały się dopiero po pierwszym użyciu źródła mediów (np. po
    odtworzeniu czegoś z karty). Platformę importujemy przez loader, żeby uniknąć
    importu cyklicznego i blokowania pętli zdarzeń.
    """
    integration = await async_get_integration(hass, DOMAIN)
    platform = await integration.async_get_platform("media_source")
    platform.async_setup_runtime(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Konfiguracja pojedynczego konta Tidal z Config Entry."""
    hass.data.setdefault(DOMAIN, {})
    manager = TidalAccountManager(hass, entry)

    try:
        await manager.async_ensure_logged_in()
    except Exception as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="connection_error",
            translation_placeholders={"error": str(err)},
        ) from err

    hass.data[DOMAIN][entry.entry_id] = manager
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Usunięcie konta Tidal."""
    if DOMAIN in hass.data:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return True