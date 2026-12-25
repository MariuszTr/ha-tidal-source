"""Config Flow do autoryzacji wielu kont Tidal przez OAuth2."""
from __future__ import annotations

from typing import Any
import tidalapi
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_NAME,
    CONF_EXPIRY_TIME,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_TYPE,
    DOMAIN,
)
from .i18n import async_text


class TidalSourceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Obsługa procesu dodawania konta Tidal w GUI."""

    VERSION = 1

    def __init__(self) -> None:
        self._account_name: str = ""
        self._session: tidalapi.Session | None = None
        self._login_obj: Any = None
        self._future: Any = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Krok 1: Podanie przyjaznej nazwy konta (np. własnego lub domownika)."""
        if user_input is not None:
            self._account_name = user_input[CONF_ACCOUNT_NAME].strip()

            def _start_oauth():
                quality = getattr(
                    tidalapi.Quality,
                    "high_lossless",
                    getattr(tidalapi.Quality, "lossless", "LOSSLESS"),
                )
                session = tidalapi.Session(tidalapi.Config(quality=quality))
                login, future = session.login_oauth()
                return session, login, future

            self._session, self._login_obj, self._future = (
                await self.hass.async_add_executor_job(_start_oauth)
            )
            return await self.async_step_auth()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ACCOUNT_NAME, default=async_text(self.hass, "default_account")): str}
            ),
        )

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Krok 2: Wyświetlenie linku autoryzacyjnego i zapisanie tokenów."""
        errors: dict[str, str] = {}

        if user_input is not None and self._session is not None:
            def _verify_login() -> bool:
                if self._future and not self._future.done():
                    try:
                        self._future.result(timeout=2)
                    except Exception:
                        return False
                return self._session.check_login()

            logged_in = await self.hass.async_add_executor_job(_verify_login)

            if logged_in:
                user_id = str(getattr(self._session.user, "id", self._account_name))
                await self.async_set_unique_id(f"tidal_{user_id}")
                self._abort_if_unique_id_configured()

                expiry = (
                    self._session.expiry_time.isoformat()
                    if self._session.expiry_time
                    else None
                )

                return self.async_create_entry(
                    title=f"Tidal ({self._account_name})",
                    data={
                        CONF_ACCOUNT_NAME: self._account_name,
                        CONF_TOKEN_TYPE: self._session.token_type,
                        CONF_ACCESS_TOKEN: self._session.access_token,
                        CONF_REFRESH_TOKEN: self._session.refresh_token,
                        CONF_EXPIRY_TIME: expiry,
                    },
                )

            errors["base"] = "auth_not_completed"

        uri = self._login_obj.verification_uri_complete
        if not uri.startswith("http"):
            uri = f"https://{uri}"

        return self.async_show_form(
            step_id="auth",
            data_schema=vol.Schema({}),
            description_placeholders={
                "auth_url": uri,
                "user_code": self._login_obj.user_code,
                "account_name": self._account_name,
            },
            errors=errors,
        )