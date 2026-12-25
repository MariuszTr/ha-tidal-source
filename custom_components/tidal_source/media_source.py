"""Natywne źródło mediów (MediaSource) oraz kontroler kolejki, transferu i ulubionych dla serwisu Tidal."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import json
import logging
import random
import re
import time
from typing import Any
import tidalapi
import voluptuous as vol

from homeassistant.components.media_player import (
    MediaClass,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.components.media_player.const import (
    DATA_COMPONENT as MP_DATA_COMPONENT,
)
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.components.media_source.models import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.const import ATTR_ENTITY_ID, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import TidalAccountManager
from .const import DOMAIN
from .i18n import async_text

_LOGGER = logging.getLogger(__name__)

MEDIA_SOURCE_PREFIX = f"media-source://{DOMAIN}/"
AUDIO_MIME = "audio/flac"
_PATCHED_CLASSES: dict[type, type] = {}
_RUNTIME_KEY = f"{DOMAIN}_runtime_started"
_META_CACHE: dict[str, dict[str, Any]] = {}
META_CACHE_TTL = 45.0

_EXT_TRACK_ID_RE = re.compile(r"(?:track[s]?/|id=)(\d{4,15})(?:[/?&|]|$)", re.IGNORECASE)

_CACHED_ATTR_KEYS = (
    "app_name",
    "supported_features",
    "media_title",
    "media_artist",
    "media_album_name",
    "media_image_url",
    "media_image_remotely_accessible",
    "media_duration",
    "shuffle",
    "repeat",
    "extra_state_attributes",
)


@dataclass
class TidalTrackInfo:
    """Struktura przechowująca metadane pojedynczego utworu w kolejce."""

    track_id: str
    title: str
    artist: str
    album: str
    duration: int | None
    thumb: str | None


def _safe_image(obj: Any, size: int = 640) -> str | None:
    """Bezpieczne pobieranie URL okładki z obiektów tidalapi."""
    if obj is None:
        return None
    for res in (size, 640, 320, 160):
        try:
            url = obj.image(res)
            if url:
                return url
        except Exception:
            continue
    return None


def _to_track_info(tr: Any) -> TidalTrackInfo:
    """Konwertuje obiekt utworu z tidalapi na TidalTrackInfo."""
    artist_name = tr.artist.name if getattr(tr, "artist", None) else ""
    album_obj = getattr(tr, "album", None)
    album_name = album_obj.name if album_obj else ""
    duration_raw = getattr(tr, "duration", None)
    duration = int(duration_raw) if isinstance(duration_raw, (int, float)) else None
    thumb = _safe_image(album_obj, 640) or _safe_image(tr, 640)
    return TidalTrackInfo(
        track_id=str(tr.id),
        title=tr.name,
        artist=artist_name,
        album=album_name,
        duration=duration,
        thumb=thumb,
    )


def _parse_tidal_media_id(media_id: str) -> str | None:
    """Wyciąga wewnętrzny identyfikator Tidala z URI media-source://."""
    if isinstance(media_id, str) and media_id.startswith(MEDIA_SOURCE_PREFIX):
        return media_id[len(MEDIA_SOURCE_PREFIX) :]
    return None


def _get_media_player_entity(hass: HomeAssistant, entity_id: str) -> Any | None:
    """Zwraca instancję encji media_player na podstawie entity_id."""
    comp = (
        hass.data.get(MP_DATA_COMPONENT)
        or hass.data.get("media_player")
        or hass.data.get("entity_components", {}).get("media_player")
    )
    if comp is None or not hasattr(comp, "get_entity"):
        return None
    return comp.get_entity(entity_id)


def _get_entity_effective_session(entity: Any) -> TidalPlayerSession | None:
    """Zwraca aktywną sesję własną lub odziedziczoną z grupy dla danej encji."""
    if entity is None:
        return None
    if hasattr(entity, "_get_effective_tidal_session"):
        eff = entity._get_effective_tidal_session()
        if eff is not None:
            return eff
    return getattr(entity, "_tidal_session", None)


def _estimate_current_position(hass: HomeAssistant, entity: Any) -> int:
    """Oblicza bieżącą sekundę odtwarzania na źródłowym głośniku."""
    state_obj = hass.states.get(entity.entity_id) if getattr(entity, "entity_id", None) else None
    if not state_obj:
        return 0
    attrs = state_obj.attributes or {}
    pos = float(attrs.get("media_position") or 0.0)
    dur = float(attrs.get("media_duration") or 0.0)
    updated_at = attrs.get("media_position_updated_at")
    if state_obj.state == MediaPlayerState.PLAYING and updated_at:
        try:
            if isinstance(updated_at, str):
                updated_dt = dt_util.parse_datetime(updated_at)
            else:
                updated_dt = updated_at
            if updated_dt:
                elapsed = (dt_util.utcnow() - updated_dt).total_seconds()
                if elapsed > 0:
                    pos += elapsed
        except Exception:
            pass
    if dur > 0:
        pos = min(dur - 1, pos)
    return max(0, int(pos))


def _resolve_account_entry_id(
    hass: HomeAssistant, account_filter: str | None = None, entity_id: str | None = None
) -> str:
    """Rozwiązuje entry_id konta Tidal na podstawie nazwy, ID lub encji odtwarzacza."""
    accounts: dict[str, TidalAccountManager] = hass.data.get(DOMAIN, {})
    if not accounts:
        raise Unresolvable(
            translation_domain=DOMAIN,
            translation_key="no_accounts",
        )

    if account_filter and account_filter != "default":
        for eid, acc in accounts.items():
            if eid == account_filter or acc.name.lower() == account_filter.lower():
                return eid

    if entity_id:
        entity = _get_media_player_entity(hass, entity_id)
        session_obj = _get_entity_effective_session(entity)
        if session_obj:
            if session_obj.preferred_entry_id in accounts:
                return session_obj.preferred_entry_id
            if session_obj.entry_id in accounts:
                return session_obj.entry_id
            if session_obj._saved_entry_id in accounts:
                return session_obj._saved_entry_id

    return next(iter(accounts.keys()))


def _invalidate_meta_cache(entry_id: str | None = None) -> None:
    if entry_id:
        _META_CACHE.pop(entry_id, None)
    else:
        _META_CACHE.clear()


def _delete_user_playlist_sync(tidal_session: Any, playlist_id: str) -> None:
    """Usuwa własną playlistę z konta Tidal."""
    pl_obj = tidal_session.playlist(playlist_id)
    if hasattr(pl_obj, "factory"):
        pl_obj = pl_obj.factory()
    if hasattr(pl_obj, "delete"):
        pl_obj.delete()
    else:
        user_pl = tidalapi.playlist.UserPlaylist(tidal_session, playlist_id)
        user_pl.delete()


def _move_user_playlist_item_sync(
    tidal_session: Any, playlist_id: str, from_index: int, to_index: int
) -> None:
    """Przesuwa utwór we własnej playliście na serwerach Tidal i zapisuje układ."""
    if from_index == to_index:
        return
    pl_obj = tidal_session.playlist(playlist_id)
    if hasattr(pl_obj, "factory"):
        pl_obj = pl_obj.factory()

    if hasattr(pl_obj, "move_by_index"):
        pl_obj.move_by_index(from_index, to_index)
        return

    etag = getattr(pl_obj, "_etag", None)
    if not etag:
        res = tidal_session.request.request("GET", f"playlists/{playlist_id}")
        etag = res.headers.get("ETag")

    headers = {"If-None-Match": etag} if etag else None
    tidal_session.request.request(
        "POST",
        f"playlists/{playlist_id}/items/{from_index}",
        data={"toIndex": to_index},
        headers=headers,
    )


class TidalPlayerSession:
    """Zarządza kolejką odtwarzania, transferem, ulubionymi, wznawianiem i metadanymi Tidala."""

    def __init__(self, hass: HomeAssistant, entity: Any) -> None:
        self.hass = hass
        self.entity = entity
        self.active: bool = False
        self.entry_id: str = ""
        self.preferred_entry_id: str = ""
        self._original_queue: list[TidalTrackInfo] = []
        self.queue: list[TidalTrackInfo] = []
        self.current_index: int = 0
        self.shuffle: bool = False
        self.repeat: RepeatMode = RepeatMode.OFF
        self.favorite_ids: set[str] = set()
        self._favs_loaded: bool = False
        self._favs_loading: bool = False
        self.current_stream_url: str | None = None
        self.was_playing: bool = False
        self._internal_loading: bool = False
        self._last_load_ts: float = 0.0
        self._pending_seek_position: int | None = None
        self._unsub_state: Callable[[], None] | None = None

        # Pamięć ostatniej sesji do funkcji Resume
        self._saved_entry_id: str = ""
        self._saved_original_queue: list[TidalTrackInfo] = []
        self._saved_queue: list[TidalTrackInfo] = []
        self._saved_index: int = 0

        # Pamięć rozpoznanego utworu zewnętrznego (np. Chromecast z telefonu)
        self._ext_track_key: str = ""
        self._ext_track_id: str | None = None
        self._ext_resolving: bool = False

    @property
    def current_track(self) -> TidalTrackInfo | None:
        if 0 <= self.current_index < len(self.queue):
            return self.queue[self.current_index]
        return None

    @property
    def can_resume(self) -> bool:
        return bool(self._saved_queue)

    def resolve_entry_id(self, candidate: str = "default") -> str:
        """Rozwiązuje identyfikator konta (obsługuje 'default' gdy głośnik był wyłączony)."""
        accounts: dict[str, TidalAccountManager] = self.hass.data.get(DOMAIN, {})
        if candidate and candidate in accounts:
            return candidate
        if candidate:
            for eid, acc in accounts.items():
                if acc.name.lower() == candidate.lower():
                    return eid
        if self.preferred_entry_id in accounts:
            return self.preferred_entry_id
        if self.entry_id in accounts:
            return self.entry_id
        if self._saved_entry_id in accounts:
            return self._saved_entry_id
        if accounts:
            return next(iter(accounts.keys()))
        return candidate

    def select_account(self, account_key: str) -> None:
        """Ustawia aktywne konto Tidal dla tego odtwarzacza."""
        accounts: dict[str, TidalAccountManager] = self.hass.data.get(DOMAIN, {})
        chosen_id = None
        for eid, acc in accounts.items():
            if eid == account_key or acc.name.lower() == account_key.lower():
                chosen_id = eid
                break

        if chosen_id:
            self.preferred_entry_id = chosen_id
            self.entry_id = chosen_id
            self._favs_loaded = False
            self._clear_entity_cache()
            self.entity.async_write_ha_state()
            self.hass.async_create_task(self._async_refresh_favorites_cache())

    def _ensure_favs_loaded(self) -> None:
        """Upewnia się, że pamięć podręczna ulubionych utworów została pobrana."""
        if not self._favs_loaded and not self._favs_loading:
            self._favs_loading = True
            self.hass.async_create_task(self._async_refresh_favorites_cache())

    def _is_external_tidal_app(self) -> bool:
        """Sprawdza, czy na odtwarzaczu zewnętrznie działa aplikacja TIDAL (np. Chromecast)."""
        app = getattr(self.entity, "app_name", None)
        if not app and getattr(self.entity, "entity_id", None):
            st = self.hass.states.get(self.entity.entity_id)
            if st and st.attributes:
                app = st.attributes.get("app_name")
        return str(app or "").strip().lower() == "tidal"

    def get_or_schedule_external_track_id(self) -> str | None:
        """Zwraca ID utworu podczas odtwarzania przez Chromecast lub zleca jego wyszukanie w tle."""
        if not self._is_external_tidal_app():
            return None

        state = getattr(self.entity, "state", None)
        if state not in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.PAUSED,
            MediaPlayerState.BUFFERING,
        ):
            return None

        self._ensure_favs_loaded()

        cid = str(getattr(self.entity, "media_content_id", None) or "").strip()
        if cid and not cid.startswith(MEDIA_SOURCE_PREFIX):
            if cid.isdigit() and 4 <= len(cid) <= 15:
                return cid
            m = _EXT_TRACK_ID_RE.search(cid)
            if m:
                return m.group(1)

        title = str(getattr(self.entity, "media_title", None) or "").strip()
        artist = str(getattr(self.entity, "media_artist", None) or "").strip()
        if not title:
            return None

        key = f"{artist.lower()}|{title.lower()}"
        if key == self._ext_track_key:
            return self._ext_track_id

        if not self._ext_resolving:
            self._ext_resolving = True
            self.hass.async_create_task(
                self._async_resolve_external_track(key, artist, title)
            )
        return None

    async def _async_resolve_external_track(
        self, key: str, artist: str, title: str
    ) -> str | None:
        """Wyszukuje w API Tidala ID utworu granego zewnętrznie (np. przez Chromecast)."""
        try:
            target_id = self.resolve_entry_id()
            account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
                target_id
            )
            if not account:
                return None

            session = await account.async_ensure_logged_in()
            query = f"{artist} {title}".strip()

            def _find_match() -> str | None:
                res = session.search(query, limit=10)
                tracks = res.get("tracks", []) if isinstance(res, dict) else []
                if not tracks:
                    return None
                title_low = title.lower()
                artist_low = artist.lower()
                for tr in tracks:
                    tr_title = (getattr(tr, "name", "") or "").lower()
                    tr_artist = (
                        getattr(getattr(tr, "artist", None), "name", "") or ""
                    ).lower()
                    if title_low in tr_title or tr_title in title_low:
                        if not artist_low or artist_low in tr_artist or tr_artist in artist_low:
                            return str(tr.id)
                return str(tracks[0].id)

            found_id = await self.hass.async_add_executor_job(_find_match)
            self._ext_track_key = key
            self._ext_track_id = found_id
            if not self._favs_loaded:
                await self._async_refresh_favorites_cache()
            else:
                self._clear_entity_cache()
                self.entity.async_write_ha_state()
            return found_id
        except Exception as err:
            _LOGGER.debug("Nie udało się dopasować zewnętrznego utworu Tidal: %s", err)
            self._ext_track_key = key
            self._ext_track_id = None
            return None
        finally:
            self._ext_resolving = False

    async def async_get_external_track_id(self) -> str | None:
        """Natychmiastowo zwraca lub wyszukuje ID utworu granego na Chromecaście."""
        if not self._is_external_tidal_app():
            return None

        fast_id = self.get_or_schedule_external_track_id()
        if fast_id:
            return fast_id

        title = str(getattr(self.entity, "media_title", None) or "").strip()
        artist = str(getattr(self.entity, "media_artist", None) or "").strip()
        if not title:
            return None

        key = f"{artist.lower()}|{title.lower()}"
        if key == self._ext_track_key and self._ext_track_id:
            return self._ext_track_id

        return await self._async_resolve_external_track(key, artist, title)

    def _ensure_state_listener(self) -> None:
        """Podłącza nasłuchiwanie zmian stanu odtwarzacza w pętli głównej HA."""
        if self._unsub_state is not None or not getattr(self.entity, "entity_id", None):
            return
        self._unsub_state = async_track_state_change_event(
            self.hass, [self.entity.entity_id], self._async_on_state_change
        )

    def deactivate(self) -> None:
        """Wyłącza tryb Tidala, zapisując kolejkę do ewentualnego wznowienia (Resume)."""
        if self.queue:
            self._saved_entry_id = self.entry_id
            self._saved_original_queue = list(self._original_queue)
            self._saved_queue = list(self.queue)
            self._saved_index = self.current_index

        self.active = False
        self.was_playing = False
        self._internal_loading = False
        self._pending_seek_position = None
        self.current_stream_url = None
        self._original_queue.clear()
        self.queue.clear()
        self.current_index = 0
        if self._unsub_state is not None:
            self._unsub_state()
            self._unsub_state = None
        self._clear_entity_cache()
        self._notify_linked_players()

    def _clear_entity_cache(self) -> None:
        """Czyści cache właściwości (@cached_property) w instancji encji."""
        ent_dict = getattr(self.entity, "__dict__", None)
        if isinstance(ent_dict, dict):
            for key in _CACHED_ATTR_KEYS:
                ent_dict.pop(key, None)

    def _notify_linked_players(self) -> None:
        """Odświeża stan powiązanych głośników z grupy, aby od razu przejęły app_name TIDAL."""
        comp = (
            self.hass.data.get(MP_DATA_COMPONENT)
            or self.hass.data.get("media_player")
            or self.hass.data.get("entity_components", {}).get("media_player")
        )
        if comp is None or not hasattr(comp, "entities"):
            return
        for ent in list(comp.entities):
            if ent is self.entity or not isinstance(ent, _TidalMediaPlayerMixin):
                continue
            ent_dict = getattr(ent, "__dict__", None)
            if isinstance(ent_dict, dict):
                for key in _CACHED_ATTR_KEYS:
                    ent_dict.pop(key, None)
            if getattr(ent, "hass", None) is not None and getattr(ent, "entity_id", None):
                try:
                    ent.async_write_ha_state()
                except Exception:
                    pass

    async def _async_apply_pending_seek(self) -> None:
        """Przewija utwór do zadanej sekundy po tym, jak nowy głośnik rozpocznie odtwarzanie."""
        seek_pos = self._pending_seek_position
        self._pending_seek_position = None
        if not seek_pos or seek_pos <= 2:
            return
        await asyncio.sleep(1.2)
        if not self.active or not getattr(self.entity, "entity_id", None):
            return
        try:
            await self.hass.services.async_call(
                "media_player",
                "media_seek",
                {"entity_id": self.entity.entity_id, "seek_position": seek_pos},
                blocking=False,
            )
        except Exception as err:
            _LOGGER.debug("Nie udało się przewinąć utworu po transferze: %s", err)

    async def async_transfer_from(
        self,
        source_entity: Any,
        seek_override: int | None = None,
        stop_source: bool = True,
    ) -> None:
        """Przenosi kolejkę, bieżący utwór i pozycję czasu ze źródłowego głośnika na ten głośnik."""
        if source_entity is None or source_entity is self.entity:
            return

        source_session = _get_entity_effective_session(source_entity)
        if not source_session:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="source_no_session",
            )

        src_queue = source_session.queue if source_session.active else source_session._saved_queue
        src_orig_queue = (
            source_session._original_queue
            if source_session.active
            else source_session._saved_original_queue
        )
        src_entry_id = (
            source_session.entry_id
            or source_session.preferred_entry_id
            or source_session._saved_entry_id
        )
        src_index = (
            source_session.current_index
            if source_session.active
            else source_session._saved_index
        )

        if not src_queue or not src_entry_id:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="nothing_to_transfer",
            )

        seek_pos = (
            seek_override
            if seek_override is not None and seek_override > 0
            else _estimate_current_position(self.hass, source_entity)
        )

        self.entry_id = src_entry_id
        self.preferred_entry_id = source_session.preferred_entry_id or src_entry_id
        self._original_queue = list(src_orig_queue) if src_orig_queue else list(src_queue)
        self.queue = list(src_queue)
        self.current_index = src_index if 0 <= src_index < len(self.queue) else 0
        self.shuffle = source_session.shuffle
        self.repeat = source_session.repeat
        self.favorite_ids = set(source_session.favorite_ids)
        self.active = True
        self._pending_seek_position = seek_pos if seek_pos > 2 else None
        self._ensure_state_listener()

        if stop_source:
            leader_ent = source_session.entity
            source_session.deactivate()
            try:
                await leader_ent.async_media_stop()
            except Exception:
                pass
            leader_ent.async_write_ha_state()

        await self._async_play_current()

    async def _async_refresh_favorites_cache(self) -> None:
        """Pobiera w tle listę ID ulubionych utworów dla bieżącego konta."""
        target_id = self.resolve_entry_id(self.preferred_entry_id or self.entry_id)
        account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
            target_id
        )
        if not account:
            self._favs_loading = False
            return
        try:
            session = await account.async_ensure_logged_in()

            def _fetch_fav_ids() -> set[str]:
                favs = session.user.favorites.tracks(limit=500)
                return {str(t.id) for t in favs}

            self.favorite_ids = await self.hass.async_add_executor_job(_fetch_fav_ids)
            self._favs_loaded = True
            self._clear_entity_cache()
            self.entity.async_write_ha_state()
            self._notify_linked_players()
        except Exception as err:
            _LOGGER.debug("Nie udało się odświeżyć listy ulubionych Tidal: %s", err)
        finally:
            self._favs_loading = False

    async def async_set_favorite(self, add: bool | None = None) -> bool:
        """Dodaje, usuwa lub przełącza (toggle) bieżący utwór w Ulubionych Tidal (również dla Chromecasta)."""
        if self.active and self.current_track:
            track_id = self.current_track.track_id
        else:
            track_id = await self.async_get_external_track_id()

        if not track_id:
            return False

        target_id = self.resolve_entry_id(self.preferred_entry_id or self.entry_id)
        account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
            target_id
        )
        if not account:
            return False

        if not self._favs_loaded:
            await self._async_refresh_favorites_cache()

        session = await account.async_ensure_logged_in()
        currently_fav = track_id in self.favorite_ids
        target_state = (not currently_fav) if add is None else add

        def _update_fav() -> None:
            if target_state:
                session.user.favorites.add_track(track_id)
            else:
                session.user.favorites.remove_track(track_id)

        await self.hass.async_add_executor_job(_update_fav)

        if target_state:
            self.favorite_ids.add(track_id)
        else:
            self.favorite_ids.discard(track_id)

        _invalidate_meta_cache(target_id)
        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()
        return target_state

    async def async_enqueue_track(
        self, entry_id: str, track_id: str, play_next: bool = False
    ) -> None:
        """Dopisuje utwór do aktywnej kolejki (jako następny lub na koniec)."""
        resolved_eid = self.resolve_entry_id(entry_id)
        account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
            resolved_eid
        )
        if not account:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="account_not_found",
                translation_placeholders={"account": resolved_eid},
            )

        clean_tid = str(track_id).split("|")[0].split("/")[0].strip()
        session = await account.async_ensure_logged_in()

        def _fetch_track() -> TidalTrackInfo:
            tr = session.track(clean_tid)
            return _to_track_info(tr)

        track_info = await self.hass.async_add_executor_job(_fetch_track)

        if not self.active and self._saved_queue:
            self.entry_id = self._saved_entry_id or resolved_eid
            self._original_queue = list(self._saved_original_queue)
            self.queue = list(self._saved_queue)
            self.current_index = (
                self._saved_index if 0 <= self._saved_index < len(self.queue) else 0
            )
            self.active = True
            self._ensure_state_listener()

        if not self.active or not self.queue:
            self.entry_id = resolved_eid
            self.preferred_entry_id = resolved_eid
            self._original_queue = [track_info]
            self.queue = [track_info]
            self.current_index = 0
            self.active = True
            self._ensure_state_listener()
            self.hass.async_create_task(self._async_refresh_favorites_cache())
            await self._async_play_current()
            return

        if play_next:
            insert_pos = min(len(self.queue), self.current_index + 1)
            self.queue.insert(insert_pos, track_info)
        else:
            self.queue.append(track_info)

        self._original_queue.append(track_info)
        self._saved_entry_id = self.entry_id
        self._saved_queue = list(self.queue)
        self._saved_original_queue = list(self._original_queue)
        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    async def async_remove_queue_index(self, index: int) -> None:
        """Usuwa utwór o wskazanym indeksie z bieżącej kolejki."""
        if not self.active or not (0 <= index < len(self.queue)):
            return

        removed = self.queue.pop(index)
        for i, orig_t in enumerate(self._original_queue):
            if orig_t.track_id == removed.track_id:
                self._original_queue.pop(i)
                break

        if not self.queue:
            self.deactivate()
            await self.entity.async_media_stop()
            return

        if index < self.current_index:
            self.current_index -= 1
        elif index == self.current_index:
            if self.current_index >= len(self.queue):
                self.current_index = 0
            await self._async_play_current()
            return

        self._saved_queue = list(self.queue)
        self._saved_original_queue = list(self._original_queue)
        self._saved_index = self.current_index
        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    async def async_clear_queue(self) -> None:
        """Czyści całą bieżącą oraz zapisaną kolejkę i zatrzymuje odtwarzanie."""
        self._original_queue.clear()
        self.queue.clear()
        self.current_index = 0
        self._saved_entry_id = ""
        self._saved_original_queue.clear()
        self._saved_queue.clear()
        self._saved_index = 0
        was_active = self.active
        self.deactivate()
        if was_active:
            try:
                await self.entity.async_media_stop()
            except Exception:
                pass
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    async def async_move_queue_item(self, from_index: int, to_index: int) -> None:
        """Przesuwa utwór w bieżącej kolejce z pozycji from_index na to_index."""
        if not self.active and self._saved_queue:
            self.entry_id = self._saved_entry_id
            self._original_queue = list(self._saved_original_queue)
            self.queue = list(self._saved_queue)
            self.current_index = self._saved_index
            self.active = True
            self._ensure_state_listener()

        if (
            not self.active
            or not (0 <= from_index < len(self.queue))
            or not (0 <= to_index < len(self.queue))
            or from_index == to_index
        ):
            return

        moved_track = self.queue.pop(from_index)
        self.queue.insert(to_index, moved_track)

        if from_index == self.current_index:
            self.current_index = to_index
        elif from_index < self.current_index <= to_index:
            self.current_index -= 1
        elif to_index <= self.current_index < from_index:
            self.current_index += 1

        self._saved_queue = list(self.queue)
        self._saved_index = self.current_index
        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    async def async_resume(
        self, seek_position: int | None = None, **kwargs: Any
    ) -> None:
        """Wznawia ostatnio odtwarzaną kolejkę od zapamiętanego utworu.

        Gdy podano seek_position (sekundy), pozycja trafia do żądania LOAD jako
        current_time, więc głośnik od razu startuje w tym miejscu utworu, bez
        słyszalnego początku i późniejszego przewijania.
        """
        if seek_position is not None and int(seek_position) > 2:
            extra = dict(kwargs.get("extra") or {})
            extra["current_time"] = int(seek_position)
            kwargs["extra"] = extra

        if self.active and self.queue:
            await self._async_play_current(**kwargs)
            return

        if not self._saved_queue or not self._saved_entry_id:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="nothing_to_resume",
            )

        self.entry_id = self._saved_entry_id
        self.preferred_entry_id = self._saved_entry_id
        self._original_queue = list(self._saved_original_queue)
        self.queue = list(self._saved_queue)
        self.current_index = (
            self._saved_index if 0 <= self._saved_index < len(self.queue) else 0
        )
        self.active = True
        self._ensure_state_listener()
        self.hass.async_create_task(self._async_refresh_favorites_cache())
        await self._async_play_current(**kwargs)

    def apply_shuffle(self, enable: bool) -> None:
        """Włącza lub wyłącza losową kolejność utworów z zachowaniem aktualnie granego."""
        self.shuffle = enable
        if not self.queue:
            self._clear_entity_cache()
            self.entity.async_write_ha_state()
            self._notify_linked_players()
            return

        current = self.current_track
        if enable:
            if current is not None:
                orig_idx = self._find_index_in_original(current)
                remaining = [
                    t
                    for idx, t in enumerate(self._original_queue)
                    if idx != orig_idx
                ]
                random.shuffle(remaining)
                self.queue = [current, *remaining]
                self.current_index = 0
            else:
                shuffled = list(self._original_queue)
                random.shuffle(shuffled)
                self.queue = shuffled
                self.current_index = 0
        else:
            self.queue = list(self._original_queue)
            if current is not None:
                self.current_index = self._find_index_in_original(current)
            else:
                self.current_index = 0

        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    def set_repeat(self, repeat: RepeatMode) -> None:
        """Ustawia tryb powtarzania kolejki (OFF / ALL / ONE)."""
        self.repeat = repeat
        self._clear_entity_cache()
        self.entity.async_write_ha_state()
        self._notify_linked_players()

    def _find_index_in_original(self, track: TidalTrackInfo) -> int:
        for idx, t in enumerate(self._original_queue):
            if t.track_id == track.track_id:
                return idx
        return 0

    @callback
    def _async_on_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Reaguje na zmiany stanu encji w HA (np. przejście z PLAYING do IDLE)."""
        if not self.active:
            return

        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None:
            return

        state_str = new_state.state
        old_state_str = old_state.state if old_state else None

        if state_str == MediaPlayerState.PLAYING:
            self.was_playing = True
            self._notify_linked_players()
            if self._pending_seek_position is not None:
                self.hass.async_create_task(self._async_apply_pending_seek())
            return

        if self._internal_loading or (time.monotonic() - self._last_load_ts) < 2.5:
            return

        if state_str == MediaPlayerState.IDLE and (
            self.was_playing or old_state_str == MediaPlayerState.PLAYING
        ):
            media_status = getattr(self.entity, "media_status", None) or getattr(
                self.entity, "_media_status", None
            )
            idle_reason = (
                getattr(media_status, "idle_reason", None) if media_status else None
            )
            if idle_reason not in ("CANCELLED", "INTERRUPTED", "ERROR"):
                self.was_playing = False
                self._internal_loading = True
                self.hass.async_create_task(self.async_on_track_finished())

    @callback
    def handle_cast_media_status_in_loop(self, media_status: Any) -> None:
        """Bezpieczna wątkowo obsługa statusu z pychromecast wewnątrz pętli głównej HA."""
        if not self.active or media_status is None:
            return

        player_state = getattr(media_status, "player_state", None)
        idle_reason = getattr(media_status, "idle_reason", None)

        if player_state == "PLAYING":
            self.was_playing = True
            if self._pending_seek_position is not None:
                self.hass.async_create_task(self._async_apply_pending_seek())
            return

        if self._internal_loading or (time.monotonic() - self._last_load_ts) < 2.0:
            return

        if player_state == "IDLE" and idle_reason == "FINISHED":
            self.was_playing = False
            self._internal_loading = True
            self.hass.async_create_task(self.async_on_track_finished())

    async def async_play_tidal_id(self, tidal_id: str, **kwargs: Any) -> None:
        """Buduje kolejkę lub wykonuje akcję specjalną."""
        parts = tidal_id.split("/")

        if parts[0] == "resume":
            await self.async_resume(**kwargs)
            return
        if parts[0] == "toggle_favorite":
            await self.async_set_favorite(None)
            return
        if len(parts) >= 2 and parts[0] == "select_account":
            self.select_account(parts[1])
            return
        if len(parts) >= 2 and parts[0] == "queue_index":
            await self.async_play_queue_index(int(parts[1]), **kwargs)
            return
        if len(parts) >= 3 and parts[1] == "queue_index":
            await self.async_play_queue_index(int(parts[2]), **kwargs)
            return
        if len(parts) >= 2 and parts[0] == "remove_queue_index":
            await self.async_remove_queue_index(int(parts[1]))
            return
        if parts[0] == "clear_queue":
            await self.async_clear_queue()
            return
        if len(parts) >= 3 and parts[0] == "move_queue_item":
            await self.async_move_queue_item(int(parts[1]), int(parts[2]))
            return

        if len(parts) >= 2 and parts[0] == "transfer_from":
            src_entity_id = parts[1]
            seek_val = int(float(parts[2])) if len(parts) >= 3 and parts[2].isdigit() else None
            src_entity = _get_media_player_entity(self.hass, src_entity_id)
            if src_entity:
                await self.async_transfer_from(src_entity, seek_override=seek_val, stop_source=True)
            return

        if len(parts) >= 4 and parts[1] == "enqueue":
            play_next = parts[2] == "next"
            await self.async_enqueue_track(parts[0], parts[3], play_next=play_next)
            return

        if len(parts) >= 3 and parts[1] == "delete_playlist":
            resolved_eid = self.resolve_entry_id(parts[0])
            account = self.hass.data.get(DOMAIN, {}).get(resolved_eid)
            if account:
                t_sess = await account.async_ensure_logged_in()
                await self.hass.async_add_executor_job(
                    _delete_user_playlist_sync, t_sess, parts[2]
                )
                _invalidate_meta_cache(resolved_eid)
            return

        if len(parts) >= 5 and parts[1] == "move_playlist_item":
            resolved_eid = self.resolve_entry_id(parts[0])
            account = self.hass.data.get(DOMAIN, {}).get(resolved_eid)
            if account:
                t_sess = await account.async_ensure_logged_in()
                await self.hass.async_add_executor_job(
                    _move_user_playlist_item_sync,
                    t_sess,
                    parts[2],
                    int(parts[3]),
                    int(parts[4]),
                )
                _invalidate_meta_cache(resolved_eid)
            return

        if len(parts) < 2:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="invalid_identifier",
                translation_placeholders={"identifier": tidal_id},
            )

        entry_id = self.resolve_entry_id(parts[0])
        section = parts[1]
        item_id = parts[2].split("|")[0] if len(parts) > 2 else ""
        ctx_type = parts[3] if len(parts) > 3 else None
        ctx_id = "/".join(parts[4:]) if len(parts) > 4 else None

        account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
            entry_id
        )
        if not account:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="account_not_found",
                translation_placeholders={"account": entry_id},
            )

        session = await account.async_ensure_logged_in()

        def _build_queue() -> tuple[list[TidalTrackInfo], int, bool]:
            raw_tracks: list[Any] = []
            start_idx = 0
            specific_track_selected = False

            if section == "track":
                specific_track_selected = True
                if ctx_type and ctx_id:
                    try:
                        if ctx_type == "album":
                            raw_tracks = session.album(ctx_id).tracks()
                        elif ctx_type == "playlist":
                            raw_tracks = session.playlist(ctx_id).tracks()
                        elif ctx_type == "mix":
                            raw_tracks = session.mix(ctx_id).items()
                        elif ctx_type == "tracks":
                            raw_tracks = session.user.favorites.tracks(limit=300)
                        elif ctx_type == "artist":
                            raw_tracks = session.artist(ctx_id).get_top_tracks()
                        elif ctx_type == "search":
                            raw_tracks = session.search(ctx_id, limit=30).get(
                                "tracks", []
                            )
                    except Exception:
                        raw_tracks = []

                if raw_tracks:
                    q = [_to_track_info(tr) for tr in raw_tracks]
                    for idx, t_info in enumerate(q):
                        if t_info.track_id == str(item_id):
                            start_idx = idx
                            break
                    return q, start_idx, specific_track_selected

                tr = session.track(item_id)
                return [_to_track_info(tr)], 0, True

            if section == "album":
                raw_tracks = session.album(item_id).tracks()
            elif section == "playlist":
                raw_tracks = session.playlist(item_id).tracks()
            elif section == "mix":
                raw_tracks = session.mix(item_id).items()
            elif section == "tracks":
                raw_tracks = session.user.favorites.tracks(limit=300)
            elif section == "artist":
                art = session.artist(item_id)
                try:
                    raw_tracks = art.get_top_tracks()
                except Exception:
                    albums = art.get_albums()
                    if albums:
                        raw_tracks = albums[0].tracks()
            elif section == "search" and item_id:
                if (
                    item_id in ("track", "album", "playlist", "artist", "all")
                    and len(parts) > 3
                ):
                    s_type = item_id
                    s_query = "/".join(parts[3:])
                else:
                    s_type = "track"
                    s_query = "/".join(parts[2:])

                res = session.search(s_query, limit=30)
                if s_type == "album" and res.get("albums"):
                    raw_tracks = session.album(res["albums"][0].id).tracks()
                elif s_type == "playlist" and res.get("playlists"):
                    raw_tracks = session.playlist(res["playlists"][0].id).tracks()
                elif s_type == "artist" and res.get("artists"):
                    art = session.artist(res["artists"][0].id)
                    try:
                        raw_tracks = art.get_top_tracks()
                    except Exception:
                        albums = art.get_albums()
                        if albums:
                            raw_tracks = albums[0].tracks()
                else:
                    raw_tracks = res.get("tracks", [])

            return [_to_track_info(tr) for tr in raw_tracks], 0, False

        orig_queue, start_index, specific_selected = (
            await self.hass.async_add_executor_job(_build_queue)
        )
        if not orig_queue:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="nothing_to_play",
            )

        self.entry_id = entry_id
        self.preferred_entry_id = entry_id
        self._original_queue = list(orig_queue)

        if self.shuffle and len(orig_queue) > 1:
            if specific_selected:
                first_track = orig_queue[start_index]
                rest = [
                    t for idx, t in enumerate(orig_queue) if idx != start_index
                ]
                random.shuffle(rest)
                self.queue = [first_track, *rest]
                self.current_index = 0
            else:
                shuffled = list(orig_queue)
                random.shuffle(shuffled)
                self.queue = shuffled
                self.current_index = 0
        else:
            self.queue = list(orig_queue)
            self.current_index = start_index

        self.active = True
        self._ensure_state_listener()
        self.hass.async_create_task(self._async_refresh_favorites_cache())

        await self._async_play_current(**kwargs)

    async def async_play_queue_index(self, index: int, **kwargs: Any) -> None:
        """Odtwarza utwór o podanym indeksie bezpośrednio z bieżącej kolejki."""
        if not self.active and self._saved_queue:
            self.entry_id = self._saved_entry_id
            self.preferred_entry_id = self._saved_entry_id
            self._original_queue = list(self._saved_original_queue)
            self.queue = list(self._saved_queue)
            self.active = True
            self._ensure_state_listener()

        if not self.active or not (0 <= index < len(self.queue)):
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="index_out_of_range",
                translation_placeholders={"index": str(index)},
            )
        self.current_index = index
        await self._async_play_current(**kwargs)

    async def async_next_track(self) -> None:
        """Przechodzi do następnego utworu w kolejce."""
        if not self.active or not self.queue:
            return
        if self.current_index + 1 < len(self.queue):
            self.current_index += 1
        else:
            self.current_index = 0
        await self._async_play_current()

    async def async_previous_track(self) -> None:
        """Przechodzi do poprzedniego utworu w kolejce."""
        if not self.active or not self.queue:
            return
        if self.current_index > 0:
            self.current_index -= 1
        else:
            self.current_index = len(self.queue) - 1
        await self._async_play_current()

    async def async_on_track_finished(self) -> None:
        """Automatyczne przejście do kolejnego utworu po zakończeniu bieżącego."""
        if not self.active or not self.queue:
            self._internal_loading = False
            return

        if self.repeat == RepeatMode.ONE:
            await self._async_play_current()
            return

        if self.current_index + 1 < len(self.queue):
            self.current_index += 1
            await self._async_play_current()
            return

        if self.repeat == RepeatMode.ALL:
            if self.shuffle and len(self._original_queue) > 1:
                shuffled = list(self._original_queue)
                random.shuffle(shuffled)
                self.queue = shuffled
            self.current_index = 0
            await self._async_play_current()
            return

        self.deactivate()
        self.entity.async_write_ha_state()

    async def _async_play_current(self, **kwargs: Any) -> None:
        """Pobiera bezpośredni URL FLAC i wysyła go wraz z metadanymi Cast do odtwarzacza."""
        track = self.current_track
        if not track:
            self.deactivate()
            return

        account: TidalAccountManager | None = self.hass.data.get(DOMAIN, {}).get(
            self.entry_id
        )
        if not account:
            self.deactivate()
            return

        self._saved_entry_id = self.entry_id
        self._saved_original_queue = list(self._original_queue)
        self._saved_queue = list(self.queue)
        self._saved_index = self.current_index

        self._internal_loading = True
        self.was_playing = False
        self._last_load_ts = time.monotonic()

        try:
            session = await account.async_ensure_logged_in()

            def _get_stream() -> str:
                return session.track(track.track_id).get_url()

            stream_url = await self.hass.async_add_executor_job(_get_stream)
            self.current_stream_url = stream_url

            extra = dict(kwargs.get("extra") or {})
            extra["title"] = track.title
            if track.thumb:
                extra["thumb"] = track.thumb
            extra["stream_type"] = "BUFFERED"

            metadata: dict[str, Any] = {
                "metadataType": 3,
                "title": track.title,
                "artist": track.artist,
                "albumName": track.album,
                "images": [{"url": track.thumb}] if track.thumb else [],
            }
            if track.duration:
                metadata["duration"] = track.duration
            extra["metadata"] = metadata
            kwargs["extra"] = extra

            self._clear_entity_cache()
            await super(_TidalMediaPlayerMixin, self.entity).async_play_media(
                AUDIO_MIME, stream_url, **kwargs
            )
            self._clear_entity_cache()
            self.entity.async_write_ha_state()
            self._notify_linked_players()
        except Exception as err:
            _LOGGER.error(
                "Błąd odtwarzania utworu z Tidala (%s): %s", track.title, err
            )
            self.deactivate()
        finally:
            self._internal_loading = False


class _TidalMediaPlayerMixin:
    """Mixin rozszerzający encje media_player o obsługę metadanych, okładek i kolejki Tidal."""

    def _get_or_create_tidal_session(self) -> TidalPlayerSession:
        session: TidalPlayerSession | None = getattr(self, "_tidal_session", None)
        if session is None:
            session = TidalPlayerSession(self.hass, self)
            self._tidal_session = session
        return session

    def _get_active_tidal_session(self) -> TidalPlayerSession | None:
        session: TidalPlayerSession | None = getattr(self, "_tidal_session", None)
        if session and session.active:
            return session
        return None

    def _get_linked_tidal_leader(self) -> Any | None:
        """Zwraca encję grupy (lidera), jeśli ten głośnik odtwarza strumień Tidal w ramach grupy."""
        if self._get_active_tidal_session() is not None:
            return None

        if self.state not in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.PAUSED,
            MediaPlayerState.BUFFERING,
        ):
            return None

        comp = (
            self.hass.data.get(MP_DATA_COMPONENT)
            or self.hass.data.get("media_player")
            or self.hass.data.get("entity_components", {}).get("media_player")
        )
        if comp is None or not hasattr(comp, "entities"):
            return None

        my_cid = super().media_content_id
        my_title = super().media_title
        my_mz_uuids = {
            str(k) for k in (getattr(self, "_mz_media_status", None) or {}).keys()
        }

        for other in list(comp.entities):
            if other is self or not isinstance(other, _TidalMediaPlayerMixin):
                continue

            other_session = other._get_active_tidal_session()
            other_app = (
                "TIDAL"
                if other_session
                else str(super(_TidalMediaPlayerMixin, other).app_name or "").strip()
            )
            if not other_session and other_app.lower() != "tidal":
                continue

            if not other_session and other.state not in (
                MediaPlayerState.PLAYING,
                MediaPlayerState.PAUSED,
                MediaPlayerState.BUFFERING,
            ):
                continue

            # 1. Powiązanie przez Google Cast Multizone (głośnik należy do grającej grupy Cast)
            other_uuid = getattr(getattr(other, "_cast_info", None), "uuid", None)
            if other_uuid and str(other_uuid) in my_mz_uuids:
                return other

            # 2. Powiązanie przez grupę Home Assistant (group_members / _entities / entity_id)
            other_state_obj = (
                self.hass.states.get(other.entity_id)
                if getattr(other, "entity_id", None)
                else None
            )
            attr_members = (
                other_state_obj.attributes.get("entity_id")
                or other_state_obj.attributes.get("group_members")
                if other_state_obj and other_state_obj.attributes
                else None
            )
            group_members = (
                getattr(other, "group_members", None)
                or getattr(other, "_entities", None)
                or attr_members
            )
            if group_members and self.entity_id in group_members:
                return other

            # 3. Powiązanie po identycznym URL strumienia (media_content_id)
            other_cid = (
                (other_session.current_stream_url if other_session else None)
                or super(_TidalMediaPlayerMixin, other).media_content_id
            )
            if my_cid and other_cid and my_cid == other_cid:
                return other

            # 4. Powiązanie po tym samym tytule aktualnie granego utworu
            other_title = (
                (
                    other_session.current_track.title
                    if (other_session and other_session.current_track)
                    else None
                )
                or super(_TidalMediaPlayerMixin, other).media_title
            )
            if my_title and other_title and my_title == other_title:
                return other

        return None

    def _get_effective_tidal_session(self) -> TidalPlayerSession | None:
        """Zwraca własną sesję Tidal lub sesję odziedziczoną z aktywnej grupy głośników."""
        session = self._get_active_tidal_session()
        if session:
            return session
        leader = self._get_linked_tidal_leader()
        if leader:
            return leader._get_active_tidal_session()
        return None

    @property
    def app_name(self) -> str | None:
        if self._get_effective_tidal_session() or self._get_linked_tidal_leader():
            return "TIDAL"
        return super().app_name

    @property
    def media_title(self) -> str | None:
        session = self._get_effective_tidal_session()
        if session and session.current_track:
            return session.current_track.title
        return super().media_title

    @property
    def media_artist(self) -> str | None:
        session = self._get_effective_tidal_session()
        if session and session.current_track:
            return session.current_track.artist
        return super().media_artist

    @property
    def media_album_name(self) -> str | None:
        session = self._get_effective_tidal_session()
        if session and session.current_track:
            return session.current_track.album
        return super().media_album_name

    @property
    def media_duration(self) -> int | None:
        orig_dur = super().media_duration
        if orig_dur:
            return orig_dur
        session = self._get_effective_tidal_session()
        if session and session.current_track:
            return session.current_track.duration
        return None

    @property
    def media_image_url(self) -> str | None:
        session = self._get_effective_tidal_session()
        if session and session.current_track and session.current_track.thumb:
            return session.current_track.thumb
        return super().media_image_url

    @property
    def media_image_remotely_accessible(self) -> bool:
        session = self._get_effective_tidal_session()
        if session and session.current_track and session.current_track.thumb:
            return True
        return super().media_image_remotely_accessible

    @property
    def shuffle(self) -> bool | None:
        session = self._get_effective_tidal_session()
        if session:
            return session.shuffle
        return super().shuffle

    @property
    def repeat(self) -> RepeatMode | str | None:
        session = self._get_effective_tidal_session()
        if session:
            return session.repeat
        return super().repeat

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        orig_attrs = super().extra_state_attributes
        attrs: dict[str, Any] = dict(orig_attrs) if orig_attrs else {}

        accounts: dict[str, TidalAccountManager] = self.hass.data.get(DOMAIN, {})
        if accounts:
            attrs["tidal_accounts"] = [
                {"entry_id": eid, "name": acc.name} for eid, acc in accounts.items()
            ]

        raw_session = self._get_or_create_tidal_session()
        session = self._get_effective_tidal_session()

        selected_eid = ""
        if raw_session.preferred_entry_id in accounts:
            selected_eid = raw_session.preferred_entry_id
        elif session and session.entry_id in accounts:
            selected_eid = session.entry_id
        elif raw_session._saved_entry_id in accounts:
            selected_eid = raw_session._saved_entry_id
        elif accounts:
            selected_eid = next(iter(accounts.keys()))

        if selected_eid and selected_eid in accounts:
            attrs["tidal_entry_id"] = selected_eid
            attrs["tidal_account"] = accounts[selected_eid].name

        if session:
            cur = session.current_track
            attrs["tidal_active"] = True
            attrs["tidal_current_track_id"] = cur.track_id if cur else None
            attrs["tidal_is_favorite"] = (
                (cur.track_id in session.favorite_ids) if cur else False
            )
            attrs["tidal_can_resume"] = True
            attrs["tidal_queue_index"] = session.current_index
            attrs["tidal_queue_total"] = len(session.queue)
            attrs["tidal_queue"] = [
                {
                    "index": idx,
                    "id": t.track_id,
                    "title": t.title,
                    "artist": t.artist,
                    "album": t.album,
                    "duration": t.duration,
                    "thumb": t.thumb,
                    "is_favorite": t.track_id in session.favorite_ids,
                    "media_content_id": f"media-source://{DOMAIN}/queue_index/{idx}",
                }
                for idx, t in enumerate(session.queue)
            ]
        else:
            attrs["tidal_active"] = False
            if raw_session.can_resume:
                attrs["tidal_can_resume"] = True
                attrs["tidal_queue_index"] = raw_session._saved_index
                attrs["tidal_queue_total"] = len(raw_session._saved_queue)

            ext_track_id = raw_session.get_or_schedule_external_track_id()
            if ext_track_id:
                attrs["tidal_current_track_id"] = ext_track_id
                attrs["tidal_is_favorite"] = ext_track_id in raw_session.favorite_ids

        return attrs

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = super().supported_features
        raw_session = self._get_or_create_tidal_session()
        if self._get_effective_tidal_session():
            features |= (
                MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
                | MediaPlayerEntityFeature.SHUFFLE_SET
                | MediaPlayerEntityFeature.REPEAT_SET
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.STOP
            )
        elif raw_session._is_external_tidal_app() and self.state in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.PAUSED,
            MediaPlayerState.BUFFERING,
        ):
            features |= (
                MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.PAUSE
            )
        return features

    def new_media_status(self, media_status: Any) -> None:
        """Przechwytuje status z wątku pychromecast i przekazuje go bezpiecznie do pętli HA."""
        if hasattr(super(), "new_media_status"):
            super().new_media_status(media_status)
        session = self._get_active_tidal_session()
        if session and media_status is not None:
            self.hass.loop.call_soon_threadsafe(
                session.handle_cast_media_status_in_loop, media_status
            )

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        tidal_id = _parse_tidal_media_id(media_id)
        if tidal_id is not None:
            if (
                tidal_id.startswith("queue_index/")
                or "/queue_index/" in tidal_id
                or tidal_id.startswith("remove_queue_index/")
                or tidal_id.startswith("move_queue_item/")
                or tidal_id == "clear_queue"
                or tidal_id == "toggle_favorite"
            ):
                eff_session = self._get_effective_tidal_session()
                if eff_session is not None:
                    await eff_session.async_play_tidal_id(tidal_id, **kwargs)
                    return

            session = self._get_or_create_tidal_session()
            await session.async_play_tidal_id(tidal_id, **kwargs)
            return

        session = getattr(self, "_tidal_session", None)
        if session and not session._internal_loading:
            session.deactivate()
        await super().async_play_media(media_type, media_id, **kwargs)

    async def async_media_next_track(self) -> None:
        session = self._get_effective_tidal_session()
        if session:
            await session.async_next_track()
            return
        await super().async_media_next_track()

    async def async_media_previous_track(self) -> None:
        session = self._get_effective_tidal_session()
        if session:
            await session.async_previous_track()
            return
        await super().async_media_previous_track()

    async def async_set_shuffle(self, shuffle: bool) -> None:
        session = self._get_effective_tidal_session()
        if session:
            session.apply_shuffle(shuffle)
            return
        await super().async_set_shuffle(shuffle)

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        session = self._get_effective_tidal_session()
        if session:
            session.set_repeat(repeat)
            return
        await super().async_set_repeat(repeat)

    async def async_media_stop(self) -> None:
        session: TidalPlayerSession | None = getattr(self, "_tidal_session", None)
        if session:
            session.deactivate()
        await super().async_media_stop()

    async def async_turn_off(self) -> None:
        session: TidalPlayerSession | None = getattr(self, "_tidal_session", None)
        if session:
            session.deactivate()
        await super().async_turn_off()

    @callback
    def _async_write_ha_state(self) -> None:
        session: TidalPlayerSession | None = getattr(self, "_tidal_session", None)
        if session:
            session._clear_entity_cache()
        super()._async_write_ha_state()


def _ensure_players_patched(hass: HomeAssistant) -> None:
    """Podłącza _TidalMediaPlayerMixin do wszystkich encji media_player w HA."""
    comp = (
        hass.data.get(MP_DATA_COMPONENT)
        or hass.data.get("media_player")
        or hass.data.get("entity_components", {}).get("media_player")
    )
    if comp is None or not hasattr(comp, "entities"):
        return

    for entity in list(comp.entities):
        if isinstance(entity, _TidalMediaPlayerMixin):
            continue
        orig_cls = entity.__class__
        if orig_cls not in _PATCHED_CLASSES:
            _PATCHED_CLASSES[orig_cls] = type(
                f"TidalEnhanced_{orig_cls.__name__}",
                (_TidalMediaPlayerMixin, orig_cls),
                {},
            )
        entity.__class__ = _PATCHED_CLASSES[orig_cls]
        ent_dict = getattr(entity, "__dict__", None)
        if isinstance(ent_dict, dict):
            for key in _CACHED_ATTR_KEYS:
                ent_dict.pop(key, None)
        if getattr(entity, "hass", None) is not None and getattr(entity, "entity_id", None):
            try:
                entity.async_write_ha_state()
            except Exception:
                pass


def _register_tidal_services(hass: HomeAssistant) -> None:
    """Rejestruje akcje (services) do zarządzania kolejką, transferem, ulubionymi i wyszukiwaniem."""
    if hass.services.has_service(DOMAIN, "transfer_playback"):
        return

    async def _handle_favorite(call: ServiceCall, mode: bool | None) -> None:
        _ensure_players_patched(hass)
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            if not entity:
                continue
            session = _get_entity_effective_session(entity)
            if session is None:
                session = TidalPlayerSession(hass, entity)
                entity._tidal_session = session
            await session.async_set_favorite(mode)

    async def _srv_toggle_fav(call: ServiceCall) -> None:
        await _handle_favorite(call, None)

    async def _srv_add_fav(call: ServiceCall) -> None:
        await _handle_favorite(call, True)

    async def _srv_remove_fav(call: ServiceCall) -> None:
        await _handle_favorite(call, False)

    async def _srv_resume(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session = _get_entity_effective_session(entity)
            if session:
                await session.async_resume(seek_position=call.data.get("seek_position"))

    async def _srv_transfer_playback(call: ServiceCall) -> None:
        """Przenosi aktywne odtwarzanie Tidal z jednego głośnika na drugi."""
        _ensure_players_patched(hass)
        source_eid: str = call.data["source_entity_id"]
        target_eid: str = call.data["target_entity_id"]
        seek_pos: int | None = call.data.get("seek_position")
        stop_source: bool = bool(call.data.get("stop_source", True))

        if source_eid == target_eid:
            return

        source_entity = _get_media_player_entity(hass, source_eid)
        target_entity = _get_media_player_entity(hass, target_eid)
        if not source_entity or not target_entity:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="players_not_found",
            )

        target_session: TidalPlayerSession | None = getattr(
            target_entity, "_tidal_session", None
        )
        if target_session is None:
            target_session = TidalPlayerSession(hass, target_entity)
            target_entity._tidal_session = target_session

        await target_session.async_transfer_from(
            source_entity, seek_override=seek_pos, stop_source=stop_source
        )

    async def _srv_select_account(call: ServiceCall) -> None:
        _ensure_players_patched(hass)
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        account_filter: str = call.data["account"].strip()

        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            if entity:
                session: TidalPlayerSession | None = getattr(
                    entity, "_tidal_session", None
                )
                if session is None:
                    session = TidalPlayerSession(hass, entity)
                    entity._tidal_session = session
                session.select_account(account_filter)

    async def _srv_add_to_queue(call: ServiceCall) -> None:
        _ensure_players_patched(hass)
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        track_id: str = str(call.data["track_id"]).split("|")[0].split("/")[0].strip()
        play_next: bool = bool(call.data.get("play_next", False))
        account_filter: str | None = call.data.get("account")

        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            if not entity:
                continue
            session_obj = _get_entity_effective_session(entity)
            if session_obj is None:
                session_obj = TidalPlayerSession(hass, entity)
                entity._tidal_session = session_obj

            chosen_entry_id = _resolve_account_entry_id(hass, account_filter, eid)
            await session_obj.async_enqueue_track(
                chosen_entry_id, track_id, play_next=play_next
            )

    async def _srv_remove_from_queue(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        index: int = int(call.data["index"])
        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session_obj = _get_entity_effective_session(entity)
            if session_obj:
                await session_obj.async_remove_queue_index(index)

    async def _srv_clear_queue(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session_obj = _get_entity_effective_session(entity)
            if session_obj:
                await session_obj.async_clear_queue()

    async def _srv_save_queue_as_playlist(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        pl_name: str = call.data["playlist_name"].strip()
        pl_desc: str = call.data.get("playlist_description", "")
        account_filter: str | None = call.data.get("account")

        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session_obj = _get_entity_effective_session(entity)
            if not session_obj:
                continue
            tracks_source = session_obj.queue or session_obj._saved_queue
            if not tracks_source:
                continue

            track_ids = [t.track_id for t in tracks_source if t.track_id]
            if not track_ids:
                continue

            chosen_entry_id = _resolve_account_entry_id(hass, account_filter, eid)
            account: TidalAccountManager = hass.data[DOMAIN][chosen_entry_id]
            tidal_session = await account.async_ensure_logged_in()

            def _create_and_populate() -> None:
                created = tidal_session.user.create_playlist(pl_name, pl_desc)
                created.add(track_ids)

            await hass.async_add_executor_job(_create_and_populate)
            _invalidate_meta_cache(chosen_entry_id)

    async def _srv_library_favorite(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID) or [])
        first_entity = entity_ids[0] if entity_ids else None
        entry_id = _resolve_account_entry_id(
            hass, call.data.get("account"), first_entity
        )
        account: TidalAccountManager = hass.data[DOMAIN][entry_id]
        tidal_session = await account.async_ensure_logged_in()

        item_type: str = call.data["item_type"]
        item_id: str = str(call.data["item_id"]).split("|")[0].split("/")[0].strip()
        action: str = call.data.get("action", "toggle")

        def _exec_lib_fav() -> bool:
            favs = tidal_session.user.favorites
            if item_type == "track":
                is_fav = any(str(x.id) == item_id for x in favs.tracks(limit=500))
                add_it = (not is_fav) if action == "toggle" else (action == "add")
                if add_it:
                    favs.add_track(item_id)
                else:
                    favs.remove_track(item_id)
                return add_it

            if item_type == "album":
                is_fav = any(str(x.id) == item_id for x in favs.albums())
                add_it = (not is_fav) if action == "toggle" else (action == "add")
                if add_it:
                    favs.add_album(item_id)
                else:
                    favs.remove_album(item_id)
                return add_it

            if item_type == "artist":
                is_fav = any(str(x.id) == item_id for x in favs.artists())
                add_it = (not is_fav) if action == "toggle" else (action == "add")
                if add_it:
                    favs.add_artist(item_id)
                else:
                    favs.remove_artist(item_id)
                return add_it

            if item_type == "playlist":
                try:
                    all_pls = tidal_session.user.playlist_and_favorite_playlists()
                except Exception:
                    all_pls = favs.playlists()
                is_fav = any(str(x.id) == item_id for x in all_pls)
                add_it = (not is_fav) if action == "toggle" else (action == "add")
                if add_it:
                    favs.add_playlist(item_id)
                else:
                    favs.remove_playlist(item_id)
                return add_it

            return False

        added = await hass.async_add_executor_job(_exec_lib_fav)
        _invalidate_meta_cache(entry_id)

        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session_obj = _get_entity_effective_session(entity)
            if session_obj and item_type == "track":
                if added:
                    session_obj.favorite_ids.add(item_id)
                else:
                    session_obj.favorite_ids.discard(item_id)
                session_obj._clear_entity_cache()
                entity.async_write_ha_state()
                session_obj._notify_linked_players()

    async def _srv_add_to_playlist(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID) or [])
        first_entity = entity_ids[0] if entity_ids else None
        entry_id = _resolve_account_entry_id(
            hass, call.data.get("account"), first_entity
        )
        account: TidalAccountManager = hass.data[DOMAIN][entry_id]
        tidal_session = await account.async_ensure_logged_in()

        track_id: str | None = call.data.get("track_id")
        if not track_id and first_entity:
            entity = _get_media_player_entity(hass, first_entity)
            if entity:
                session_obj = _get_entity_effective_session(entity)
                if session_obj is None:
                    session_obj = TidalPlayerSession(hass, entity)
                    entity._tidal_session = session_obj
                if session_obj.active and session_obj.current_track:
                    track_id = session_obj.current_track.track_id
                else:
                    track_id = await session_obj.async_get_external_track_id()

        if not track_id:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="no_track_id",
            )

        track_id = str(track_id).split("|")[0].split("/")[0].strip()
        playlist_id: str | None = call.data.get("playlist_id")
        new_playlist_name: str | None = call.data.get("new_playlist_name")
        new_playlist_desc: str = call.data.get("new_playlist_description", "")

        def _exec_add_to_pl() -> None:
            if new_playlist_name and new_playlist_name.strip():
                created_pl = tidal_session.user.create_playlist(
                    new_playlist_name.strip(), new_playlist_desc
                )
                created_pl.add([track_id])
                return

            if not playlist_id:
                raise Unresolvable(
                    translation_domain=DOMAIN,
                    translation_key="playlist_target_required",
                )

            pl_obj = tidal_session.playlist(playlist_id)
            if hasattr(pl_obj, "factory"):
                pl_obj = pl_obj.factory()
            if hasattr(pl_obj, "add"):
                pl_obj.add([track_id])
            else:
                user_pl = tidalapi.playlist.UserPlaylist(tidal_session, playlist_id)
                user_pl.add([track_id])

        await hass.async_add_executor_job(_exec_add_to_pl)
        _invalidate_meta_cache(entry_id)

    async def _srv_remove_from_playlist(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID) or [])
        first_entity = entity_ids[0] if entity_ids else None
        entry_id = _resolve_account_entry_id(
            hass, call.data.get("account"), first_entity
        )
        account: TidalAccountManager = hass.data[DOMAIN][entry_id]
        tidal_session = await account.async_ensure_logged_in()

        playlist_id: str = str(call.data["playlist_id"]).strip()
        track_id: str = str(call.data["track_id"]).split("|")[0].split("/")[0].strip()

        def _exec_remove_from_pl() -> None:
            pl_obj = tidal_session.playlist(playlist_id)
            if hasattr(pl_obj, "factory"):
                pl_obj = pl_obj.factory()
            if not hasattr(pl_obj, "remove_by_id"):
                pl_obj = tidalapi.playlist.UserPlaylist(tidal_session, playlist_id)
            pl_obj.remove_by_id(track_id)

        await hass.async_add_executor_job(_exec_remove_from_pl)
        _invalidate_meta_cache(entry_id)

    async def _srv_delete_playlist(call: ServiceCall) -> None:
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID) or [])
        first_entity = entity_ids[0] if entity_ids else None
        entry_id = _resolve_account_entry_id(
            hass, call.data.get("account"), first_entity
        )
        account: TidalAccountManager = hass.data[DOMAIN][entry_id]
        tidal_session = await account.async_ensure_logged_in()
        playlist_id: str = str(call.data["playlist_id"]).split("/")[0].strip()

        await hass.async_add_executor_job(
            _delete_user_playlist_sync, tidal_session, playlist_id
        )
        _invalidate_meta_cache(entry_id)

    async def _srv_play_search(call: ServiceCall) -> None:
        _ensure_players_patched(hass)
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        query: str = call.data["query"].strip()
        search_type: str = call.data.get("search_type", "track")
        account_filter: str | None = call.data.get("account")

        accounts: dict[str, TidalAccountManager] = hass.data.get(DOMAIN, {})
        if not accounts:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="no_accounts",
            )

        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            if not entity:
                continue

            chosen_entry_id = _resolve_account_entry_id(hass, account_filter, eid)
            account = accounts[chosen_entry_id]
            tidal_session = await account.async_ensure_logged_in()

            def _search_first() -> str | None:
                res = tidal_session.search(query, limit=15)
                if search_type == "album" and res.get("albums"):
                    return f"{chosen_entry_id}/album/{res['albums'][0].id}"
                if search_type == "playlist" and res.get("playlists"):
                    return f"{chosen_entry_id}/playlist/{res['playlists'][0].id}"
                if search_type == "artist" and res.get("artists"):
                    return f"{chosen_entry_id}/artist/{res['artists'][0].id}"
                if res.get("tracks"):
                    tr = res["tracks"][0]
                    return f"{chosen_entry_id}/track/{tr.id}/search/{query}"
                return None

            target_id = await hass.async_add_executor_job(_search_first)
            if not target_id:
                raise Unresolvable(
                    translation_domain=DOMAIN,
                    translation_key="no_results",
                    translation_placeholders={"query": query},
                )

            await entity.async_play_media(
                AUDIO_MIME, f"{MEDIA_SOURCE_PREFIX}{target_id}"
            )

    entity_schema = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids})
    resume_schema = entity_schema.extend(
        {vol.Optional("seek_position"): vol.All(vol.Coerce(int), vol.Range(min=0))}
    )
    transfer_schema = vol.Schema(
        {
            vol.Required("source_entity_id"): cv.entity_id,
            vol.Required("target_entity_id"): cv.entity_id,
            vol.Optional("seek_position"): vol.Coerce(int),
            vol.Optional("stop_source", default=True): cv.boolean,
        }
    )
    select_account_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("account"): cv.string,
        }
    )
    add_queue_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("track_id"): cv.string,
            vol.Optional("play_next", default=False): cv.boolean,
            vol.Optional("account"): cv.string,
        }
    )
    remove_queue_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("index"): vol.Coerce(int),
        }
    )
    save_queue_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("playlist_name"): cv.string,
            vol.Optional("playlist_description", default=""): cv.string,
            vol.Optional("account"): cv.string,
        }
    )
    lib_fav_schema = vol.Schema(
        {
            vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Optional("account"): cv.string,
            vol.Required("item_type"): vol.In(
                ["track", "album", "playlist", "artist"]
            ),
            vol.Required("item_id"): cv.string,
            vol.Optional("action", default="toggle"): vol.In(
                ["toggle", "add", "remove"]
            ),
        }
    )
    add_pl_schema = vol.Schema(
        {
            vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Optional("account"): cv.string,
            vol.Optional("track_id"): cv.string,
            vol.Optional("playlist_id"): cv.string,
            vol.Optional("new_playlist_name"): cv.string,
            vol.Optional("new_playlist_description", default=""): cv.string,
        }
    )
    remove_pl_schema = vol.Schema(
        {
            vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Optional("account"): cv.string,
            vol.Required("playlist_id"): cv.string,
            vol.Required("track_id"): cv.string,
        }
    )
    delete_pl_schema = vol.Schema(
        {
            vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Optional("account"): cv.string,
            vol.Required("playlist_id"): cv.string,
        }
    )
    search_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("query"): cv.string,
            vol.Optional("search_type", default="track"): vol.In(
                ["track", "album", "playlist", "artist"]
            ),
            vol.Optional("account"): cv.string,
        }
    )

    hass.services.async_register(
        DOMAIN, "toggle_favorite", _srv_toggle_fav, schema=entity_schema
    )
    hass.services.async_register(
        DOMAIN, "add_favorite", _srv_add_fav, schema=entity_schema
    )
    hass.services.async_register(
        DOMAIN, "remove_favorite", _srv_remove_fav, schema=entity_schema
    )
    hass.services.async_register(DOMAIN, "resume", _srv_resume, schema=resume_schema)
    hass.services.async_register(
        DOMAIN, "transfer_playback", _srv_transfer_playback, schema=transfer_schema
    )
    hass.services.async_register(
        DOMAIN, "select_account", _srv_select_account, schema=select_account_schema
    )
    hass.services.async_register(
        DOMAIN, "add_to_queue", _srv_add_to_queue, schema=add_queue_schema
    )
    hass.services.async_register(
        DOMAIN,
        "remove_from_queue",
        _srv_remove_from_queue,
        schema=remove_queue_schema,
    )
    hass.services.async_register(
        DOMAIN,
        "save_queue_as_playlist",
        _srv_save_queue_as_playlist,
        schema=save_queue_schema,
    )
    hass.services.async_register(
        DOMAIN, "library_favorite", _srv_library_favorite, schema=lib_fav_schema
    )
    hass.services.async_register(
        DOMAIN, "add_to_playlist", _srv_add_to_playlist, schema=add_pl_schema
    )
    hass.services.async_register(
        DOMAIN,
        "remove_from_playlist",
        _srv_remove_from_playlist,
        schema=remove_pl_schema,
    )
    hass.services.async_register(
        DOMAIN, "delete_playlist", _srv_delete_playlist, schema=delete_pl_schema
    )
    hass.services.async_register(
        DOMAIN, "play_search", _srv_play_search, schema=search_schema
    )
    hass.services.async_register(
        DOMAIN, "clear_queue", _srv_clear_queue, schema=entity_schema
    )

    async def _srv_move_queue_item(call: ServiceCall) -> None:
        """Przesuwa utwór w aktywnej kolejce (góra/dół lub na wybraną pozycję)."""
        entity_ids = cv.ensure_list(call.data.get(ATTR_ENTITY_ID))
        from_idx: int = int(call.data["from_index"])
        to_idx: int = int(call.data["to_index"])
        for eid in entity_ids:
            entity = _get_media_player_entity(hass, eid)
            session_obj = _get_entity_effective_session(entity)
            if session_obj:
                await session_obj.async_move_queue_item(from_idx, to_idx)

    move_queue_schema = vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Required("from_index"): vol.Coerce(int),
            vol.Required("to_index"): vol.Coerce(int),
        }
    )
    hass.services.async_register(
        DOMAIN, "move_queue_item", _srv_move_queue_item, schema=move_queue_schema
    )

    def _debug_jsonable(val: Any, depth: int = 0) -> Any:
        """Zamienia dowolny obiekt (np. MediaStatus z pychromecast) na dane możliwe do wyświetlenia."""
        if val is None or isinstance(val, (str, int, float, bool)):
            return val
        if isinstance(val, Enum):
            return val.name
        if isinstance(val, bytes):
            return repr(val)
        if hasattr(val, "isoformat"):
            return val.isoformat()
        if depth > 4:
            return str(val)
        if isinstance(val, dict):
            return {str(k): _debug_jsonable(v, depth + 1) for k, v in val.items()}
        if isinstance(val, (list, tuple, set)):
            return [_debug_jsonable(v, depth + 1) for v in list(val)[:50]]
        out: dict[str, Any] = {}
        for name in dir(val):
            if name.startswith("_"):
                continue
            try:
                attr = getattr(val, name)
            except Exception:  # noqa: BLE001
                continue
            if callable(attr):
                continue
            out[name] = _debug_jsonable(attr, depth + 1)
        return out or str(val)

    async def _srv_debug_cast_status(call: ServiceCall) -> dict[str, Any]:
        """Diagnostyka: zwraca surowy status odbiornika Cast (np. gdy gra aplikacja Tidal z telefonu)."""
        eid = cv.ensure_list(call.data[ATTR_ENTITY_ID])[0]
        entity = _get_media_player_entity(hass, eid)
        if entity is None:
            return {"error": async_text(hass, "entity_not_found", entity_id=eid)}
        try:
            app_name_native = super(_TidalMediaPlayerMixin, entity).app_name
        except Exception:  # noqa: BLE001 - encja bez mixina
            app_name_native = getattr(entity, "app_name", None)
        media_status = getattr(entity, "media_status", None) or getattr(
            entity, "_media_status", None
        )
        return {
            "entity_class": type(entity).__name__,
            "app_name_native": app_name_native,
            "app_id": getattr(entity, "app_id", None),
            "media_content_id": getattr(entity, "media_content_id", None),
            "media_status": _debug_jsonable(media_status),
        }

    hass.services.async_register(
        DOMAIN,
        "debug_cast_status",
        _srv_debug_cast_status,
        schema=entity_schema,
        supports_response=SupportsResponse.ONLY,
    )


@callback
def async_setup_runtime(hass: HomeAssistant) -> None:
    """Idempotentna inicjalizacja: patch encji media_player oraz rejestracja usług.

    Wołana z async_setup integracji (zawsze przy starcie HA) oraz z
    async_get_media_source. Nie wolno polegać wyłącznie na tym drugim, bo nie
    mamy wpływu na to, kiedy HA załaduje platformę media_source – usługi
    (resume, play_search itd.) muszą istnieć od razu po starcie.
    """
    _ensure_players_patched(hass)
    _register_tidal_services(hass)

    if hass.data.get(_RUNTIME_KEY):
        return
    hass.data[_RUNTIME_KEY] = True

    @callback
    def _on_started(_event: Event) -> None:
        _ensure_players_patched(hass)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)


async def async_get_media_source(hass: HomeAssistant) -> TidalMediaSource:
    """Rejestracja źródła Tidal (usługi i patch encji są w async_setup_runtime)."""
    async_setup_runtime(hass)
    return TidalMediaSource(hass)


class TidalMediaSource(MediaSource):
    """Implementacja drzewa katalogów i strumieniowania FLAC z Tidala."""

    name: str = "Tidal"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _get_accounts(self) -> dict[str, TidalAccountManager]:
        return self.hass.data.get(DOMAIN, {})

    def _resolve_account_id(self, candidate: str) -> str:
        accounts = self._get_accounts()
        if candidate in accounts:
            return candidate
        for eid, acc in accounts.items():
            if acc.name.lower() == candidate.lower():
                return eid
        if accounts:
            return next(iter(accounts.keys()))
        return candidate

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Fallback dla odtwarzania bezpośrednio w przeglądarce (bez encji media_player)."""
        _ensure_players_patched(self.hass)

        if not item.identifier:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="missing_identifier",
            )

        parts = item.identifier.split("/")
        if len(parts) < 2:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="invalid_identifier",
                translation_placeholders={"identifier": item.identifier},
            )

        entry_id = self._resolve_account_id(parts[0])
        item_type = parts[1]
        item_id = parts[2].split("|")[0] if len(parts) > 2 else ""

        account = self._get_accounts().get(entry_id)
        if not account:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="account_not_found",
                translation_placeholders={"account": entry_id},
            )

        session = await account.async_ensure_logged_in()

        def _resolve_stream_url() -> str:
            if item_type == "track":
                return session.track(item_id).get_url()
            if item_type == "album":
                tracks = session.album(item_id).tracks()
                if tracks:
                    return tracks[0].get_url()
            if item_type == "playlist":
                tracks = session.playlist(item_id).tracks()
                if tracks:
                    return tracks[0].get_url()
            if item_type == "mix":
                tracks = session.mix(item_id).items()
                if tracks:
                    return tracks[0].get_url()
            if item_type == "tracks":
                tracks = session.user.favorites.tracks(limit=1)
                if tracks:
                    return tracks[0].get_url()
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="unsupported_type",
                translation_placeholders={"item_type": item_type},
            )

        try:
            stream_url = await self.hass.async_add_executor_job(_resolve_stream_url)
        except Exception as err:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="stream_error",
                translation_placeholders={"error": str(err)},
            ) from err

        return PlayMedia(url=stream_url, mime_type=AUDIO_MIME)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Buduje strukturę katalogów dla zakładki Media oraz karty JS."""
        _ensure_players_patched(self.hass)
        accounts = self._get_accounts()

        if not item.identifier:
            if len(accounts) == 1:
                only_entry_id = next(iter(accounts.keys()))
                return self._build_account_root(accounts[only_entry_id], only_entry_id)

            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=entry_id,
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=AUDIO_MIME,
                    title=async_text(self.hass, "profile", name=acc.name),
                    can_play=False,
                    can_expand=True,
                )
                for entry_id, acc in accounts.items()
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier="",
                media_class=MediaClass.DIRECTORY,
                media_content_type=AUDIO_MIME,
                title=async_text(self.hass, "select_profile"),
                can_play=False,
                can_expand=True,
                children=children,
                children_media_class=MediaClass.DIRECTORY,
            )

        parts = item.identifier.split("/", 2)
        entry_id = self._resolve_account_id(parts[0])
        account = accounts.get(entry_id)
        if not account:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="account_missing",
            )

        if len(parts) == 1:
            return self._build_account_root(account, entry_id)

        session = await account.async_ensure_logged_in()
        section = parts[1]
        sub_id = parts[2] if len(parts) > 2 else None

        if section == "account_meta":
            meta_json = await self.hass.async_add_executor_job(
                self._get_account_meta_json_sync, session, account, entry_id, accounts
            )
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/account_meta",
                media_class=MediaClass.DIRECTORY,
                media_content_type=AUDIO_MIME,
                title=meta_json,
                can_play=False,
                can_expand=False,
                children=[],
            )

        return await self.hass.async_add_executor_job(
            self._browse_sync, session, entry_id, section, sub_id
        )

    def _get_account_meta_json_sync(
        self,
        session: Any,
        account: TidalAccountManager,
        entry_id: str,
        all_accounts: dict[str, TidalAccountManager],
    ) -> str:
        """Pobiera i buforuje listę własnych playlist oraz ulubionych dla wybranego konta."""
        now = time.monotonic()
        cached = _META_CACHE.get(entry_id)
        if cached and (now - cached["ts"]) < META_CACHE_TTL:
            data = dict(cached["data"])
            data["accounts"] = [
                {"entry_id": eid, "name": acc.name} for eid, acc in all_accounts.items()
            ]
            return json.dumps(data)

        user_playlists = []
        try:
            for pl in session.user.playlists():
                user_playlists.append({"id": str(pl.id), "name": pl.name})
        except Exception:
            pass

        fav_tracks: list[str] = []
        fav_albums: list[str] = []
        fav_artists: list[str] = []
        fav_playlists: list[str] = []

        try:
            fav_tracks = [str(x.id) for x in session.user.favorites.tracks(limit=500)]
        except Exception:
            pass
        try:
            fav_albums = [str(x.id) for x in session.user.favorites.albums()]
        except Exception:
            pass
        try:
            fav_artists = [str(x.id) for x in session.user.favorites.artists()]
        except Exception:
            pass
        try:
            all_pls = session.user.playlist_and_favorite_playlists()
            fav_playlists = [str(x.id) for x in all_pls]
        except Exception:
            try:
                fav_playlists = [str(x.id) for x in session.user.favorites.playlists()]
            except Exception:
                pass

        data = {
            "entry_id": entry_id,
            "account_name": account.name,
            "accounts": [
                {"entry_id": eid, "name": acc.name} for eid, acc in all_accounts.items()
            ],
            "user_playlists": user_playlists,
            "fav_tracks": fav_tracks,
            "fav_albums": fav_albums,
            "fav_artists": fav_artists,
            "fav_playlists": fav_playlists,
        }
        _META_CACHE[entry_id] = {"ts": now, "data": data}
        return json.dumps(data)

    def _build_account_root(
        self, account: TidalAccountManager, entry_id: str
    ) -> BrowseMediaSource:
        categories = [
            ("playlists", async_text(self.hass, "playlists"), MediaClass.PLAYLIST),
            ("albums", async_text(self.hass, "albums"), MediaClass.ALBUM),
            ("artists", async_text(self.hass, "artists"), MediaClass.ARTIST),
            ("tracks", async_text(self.hass, "tracks"), MediaClass.TRACK),
            ("mixes", async_text(self.hass, "mixes"), MediaClass.PLAYLIST),
        ]
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/{cat_id}",
                media_class=m_class,
                media_content_type=AUDIO_MIME,
                title=title,
                can_play=(cat_id == "tracks"),
                can_expand=True,
            )
            for cat_id, title, m_class in categories
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=entry_id,
            media_class=MediaClass.DIRECTORY,
            media_content_type=AUDIO_MIME,
            title=f"Tidal ({account.name})",
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.DIRECTORY,
        )

    def _browse_sync(
        self, session: Any, entry_id: str, section: str, sub_id: str | None
    ) -> BrowseMediaSource:
        if section == "track" and sub_id:
            track_only_id = sub_id.split("/")[0].split("|")[0]
            tr = session.track(track_only_id)
            return self._item_track(entry_id, tr)

        if section == "playlists":
            try:
                playlists = session.user.playlist_and_favorite_playlists()
            except Exception:
                playlists = session.user.playlists()

            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/playlist/{pl.id}",
                    media_class=MediaClass.PLAYLIST,
                    media_content_type=AUDIO_MIME,
                    title=pl.name,
                    can_play=True,
                    can_expand=True,
                    thumbnail=_safe_image(pl),
                )
                for pl in playlists
            ]
            return self._wrap_folder(
                f"{entry_id}/playlists",
                async_text(self.hass, "playlists"),
                children,
                children_media_class=MediaClass.PLAYLIST,
            )

        if section == "albums":
            albums = session.user.favorites.albums()
            children = [self._item_album(entry_id, alb) for alb in albums]
            return self._wrap_folder(
                f"{entry_id}/albums",
                async_text(self.hass, "albums"),
                children,
                children_media_class=MediaClass.ALBUM,
            )

        if section == "tracks":
            tracks = session.user.favorites.tracks(limit=300)
            children = [
                self._item_track(entry_id, tr, context="tracks/favorites")
                for tr in tracks
            ]
            return self._wrap_folder(
                f"{entry_id}/tracks",
                async_text(self.hass, "tracks"),
                children,
                can_play=True,
                children_media_class=MediaClass.TRACK,
            )

        if section == "artists":
            artists = session.user.favorites.artists()
            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/artist/{art.id}",
                    media_class=MediaClass.ARTIST,
                    media_content_type=AUDIO_MIME,
                    title=art.name,
                    can_play=True,
                    can_expand=True,
                    thumbnail=_safe_image(art),
                )
                for art in artists
            ]
            return self._wrap_folder(
                f"{entry_id}/artists",
                async_text(self.hass, "artists"),
                children,
                children_media_class=MediaClass.ARTIST,
            )

        if section == "mixes":
            try:
                mixes = session.mixes()
            except Exception:
                mixes = session.user.favorites.mixes()

            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/mix/{m.id}",
                    media_class=MediaClass.PLAYLIST,
                    media_content_type=AUDIO_MIME,
                    title=f"{m.title} ({m.sub_title})"
                    if getattr(m, "sub_title", None)
                    else m.title,
                    can_play=True,
                    can_expand=True,
                    thumbnail=_safe_image(m),
                )
                for m in mixes
            ]
            return self._wrap_folder(
                f"{entry_id}/mixes",
                async_text(self.hass, "mixes"),
                children,
                children_media_class=MediaClass.PLAYLIST,
            )

        if section == "playlist" and sub_id:
            pl = session.playlist(sub_id)
            tracks = pl.tracks()
            children = [
                self._item_track(entry_id, tr, context=f"playlist/{sub_id}")
                for tr in tracks
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/playlist/{sub_id}",
                media_class=MediaClass.PLAYLIST,
                media_content_type=AUDIO_MIME,
                title=pl.name,
                can_play=True,
                can_expand=True,
                thumbnail=_safe_image(pl),
                children=children,
                children_media_class=MediaClass.TRACK,
            )

        if section == "album" and sub_id:
            alb = session.album(sub_id)
            tracks = alb.tracks()
            children = [
                self._item_track(entry_id, tr, context=f"album/{sub_id}")
                for tr in tracks
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/album/{sub_id}",
                media_class=MediaClass.ALBUM,
                media_content_type=AUDIO_MIME,
                title=f"{alb.artist.name} – {alb.name}"
                if getattr(alb, "artist", None)
                else alb.name,
                can_play=True,
                can_expand=True,
                thumbnail=_safe_image(alb),
                children=children,
                children_media_class=MediaClass.TRACK,
            )

        if section == "artist" and sub_id:
            art = session.artist(sub_id)
            albums = art.get_albums()
            children = [self._item_album(entry_id, alb) for alb in albums]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/artist/{sub_id}",
                media_class=MediaClass.ARTIST,
                media_content_type=AUDIO_MIME,
                title=art.name,
                can_play=True,
                can_expand=True,
                thumbnail=_safe_image(art),
                children=children,
                children_media_class=MediaClass.ALBUM,
            )

        if section == "mix" and sub_id:
            mix = session.mix(sub_id)
            tracks = mix.items()
            children = [
                self._item_track(entry_id, tr, context=f"mix/{sub_id}")
                for tr in tracks
            ]
            return self._wrap_folder(
                f"{entry_id}/mix/{sub_id}",
                mix.title,
                children,
                can_play=True,
                children_media_class=MediaClass.TRACK,
            )

        if section == "search" and sub_id:
            search_type = "all"
            query = sub_id
            if "/" in sub_id:
                maybe_type, rest_query = sub_id.split("/", 1)
                if maybe_type in ("track", "album", "playlist", "artist", "all"):
                    search_type = maybe_type
                    query = rest_query

            res = session.search(query, limit=30)
            children: list[BrowseMediaSource] = []
            c_media_class: MediaClass | None = None

            if search_type == "track":
                c_media_class = MediaClass.TRACK
                for tr in res.get("tracks", []):
                    children.append(
                        self._item_track(entry_id, tr, context=f"search/{query}")
                    )
            elif search_type == "album":
                c_media_class = MediaClass.ALBUM
                for alb in res.get("albums", []):
                    children.append(self._item_album(entry_id, alb))
            elif search_type == "playlist":
                c_media_class = MediaClass.PLAYLIST
                for pl in res.get("playlists", []):
                    children.append(
                        BrowseMediaSource(
                            domain=DOMAIN,
                            identifier=f"{entry_id}/playlist/{pl.id}",
                            media_class=MediaClass.PLAYLIST,
                            media_content_type=AUDIO_MIME,
                            title=pl.name,
                            can_play=True,
                            can_expand=True,
                            thumbnail=_safe_image(pl),
                        )
                    )
            elif search_type == "artist":
                c_media_class = MediaClass.ARTIST
                for art in res.get("artists", []):
                    children.append(
                        BrowseMediaSource(
                            domain=DOMAIN,
                            identifier=f"{entry_id}/artist/{art.id}",
                            media_class=MediaClass.ARTIST,
                            media_content_type=AUDIO_MIME,
                            title=art.name,
                            can_play=True,
                            can_expand=True,
                            thumbnail=_safe_image(art),
                        )
                    )
            else:
                for tr in res.get("tracks", []):
                    children.append(
                        self._item_track(entry_id, tr, context=f"search/{query}")
                    )
                for alb in res.get("albums", []):
                    children.append(self._item_album(entry_id, alb))
                for pl in res.get("playlists", []):
                    children.append(
                        BrowseMediaSource(
                            domain=DOMAIN,
                            identifier=f"{entry_id}/playlist/{pl.id}",
                            media_class=MediaClass.PLAYLIST,
                            media_content_type=AUDIO_MIME,
                            title=async_text(self.hass, "tag_playlist", name=pl.name),
                            can_play=True,
                            can_expand=True,
                            thumbnail=_safe_image(pl),
                        )
                    )
                for art in res.get("artists", []):
                    children.append(
                        BrowseMediaSource(
                            domain=DOMAIN,
                            identifier=f"{entry_id}/artist/{art.id}",
                            media_class=MediaClass.ARTIST,
                            media_content_type=AUDIO_MIME,
                            title=async_text(self.hass, "tag_artist", name=art.name),
                            can_play=True,
                            can_expand=True,
                            thumbnail=_safe_image(art),
                        )
                    )

            return self._wrap_folder(
                f"{entry_id}/search/{search_type}/{query}",
                async_text(self.hass, "results", query=query),
                children,
                can_play=bool(children),
                children_media_class=c_media_class,
            )

        raise Unresolvable(
            translation_domain=DOMAIN,
            translation_key="unknown_section",
            translation_placeholders={"section": section},
        )

    def _item_album(self, entry_id: str, alb: Any) -> BrowseMediaSource:
        artist_name = alb.artist.name if getattr(alb, "artist", None) else ""
        title = f"{artist_name} – {alb.name}" if artist_name else alb.name
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry_id}/album/{alb.id}",
            media_class=MediaClass.ALBUM,
            media_content_type=AUDIO_MIME,
            title=title,
            can_play=True,
            can_expand=True,
            thumbnail=_safe_image(alb),
            children_media_class=MediaClass.TRACK,
        )

    def _item_track(
        self, entry_id: str, tr: Any, context: str | None = None
    ) -> BrowseMediaSource:
        artist_name = tr.artist.name if getattr(tr, "artist", None) else ""
        title = f"{artist_name} – {tr.name}" if artist_name else tr.name

        duration_raw = getattr(tr, "duration", None)
        if isinstance(duration_raw, (int, float)) and duration_raw > 0:
            dur_sec = int(duration_raw)
            mm, ss = divmod(dur_sec, 60)
            title = f"{title} [{mm:02d}:{ss:02d}]"

        thumb = (
            _safe_image(tr.album)
            if getattr(tr, "album", None)
            else _safe_image(tr)
        )
        identifier = f"{entry_id}/track/{tr.id}"
        if context:
            identifier = f"{identifier}/{context}"

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.TRACK,
            media_content_type=AUDIO_MIME,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=thumb,
        )

    def _wrap_folder(
        self,
        identifier: str,
        title: str,
        children: list[BrowseMediaSource],
        can_play: bool = False,
        children_media_class: MediaClass | None = None,
    ) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.DIRECTORY,
            media_content_type=AUDIO_MIME,
            title=title,
            can_play=can_play,
            can_expand=True,
            children=children,
            children_media_class=children_media_class,
        )