"""Teksty (PL/EN), których nie obsługują pliki translations Home Assistanta.

Dotyczy m.in. tytułów w przeglądarce mediów. Język pochodzi z ustawień serwera
(Ustawienia -> System -> Ogólne), a nie z profilu pojedynczego użytkownika.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant

_TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "default_account": "Main",
        "select_profile": "Tidal (Select profile)",
        "profile": "Profile: {name}",
        "playlists": "My Playlists",
        "albums": "Favorite Albums",
        "artists": "Favorite Artists",
        "tracks": "Favorite Tracks",
        "mixes": "Mixes For You",
        "results": "Results: {query}",
        "tag_playlist": "[Playlist] {name}",
        "tag_artist": "[Artist] {name}",
        "entity_not_found": "Entity not found: {entity_id}",
    },
    "pl": {
        "default_account": "Główne",
        "select_profile": "Tidal (Wybierz profil)",
        "profile": "Profil: {name}",
        "playlists": "Moje Playlisty",
        "albums": "Ulubione Albumy",
        "artists": "Ulubieni Wykonawcy",
        "tracks": "Ulubione Utwory",
        "mixes": "Miksy Dla Ciebie",
        "results": "Wyniki: {query}",
        "tag_playlist": "[Playlista] {name}",
        "tag_artist": "[Wykonawca] {name}",
        "entity_not_found": "Nie znaleziono encji {entity_id}",
    },
}


def async_text(hass: HomeAssistant, key: str, **placeholders: str) -> str:
    """Zwraca tekst w języku serwera; dla innych języków po angielsku."""
    language = (hass.config.language or "en").split("-")[0].lower()
    text = _TEXTS.get(language, _TEXTS["en"])[key]
    return text.format(**placeholders)
