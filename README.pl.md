# Tidal Native Media Source

**Polski** | [English](README.md)

Niestandardowa integracja Home Assistant: biblioteka Tidal w przeglądarce mediów i odtwarzanie na Twoich głośnikach.

> **Projekt nieoficjalny.** Nie jest powiązany z firmą TIDAL ani przez nią wspierany. Korzysta ze społecznościowej biblioteki [tidalapi](https://github.com/EbbLabs/python-tidal), więc zmiany po stronie Tidala mogą go zepsuć. Używasz na własne ryzyko i zgodnie z regulaminem Tidala.

## Funkcje

- Przeglądanie playlist, ulubionych albumów, wykonawców, utworów i miksów
- Kolejka odtwarzania: następny, poprzedni, zmiana kolejności, wznawianie
- Przenoszenie odtwarzania między głośnikami
- Zarządzanie ulubionymi i playlistami
- Wiele kont Tidal
- Interfejs po polsku i angielsku

## Wymagania

- Home Assistant 2026.3 lub nowszy
- Aktywna subskrypcja Tidal
- Odtwarzacz obsługujący strumienie FLAC (integracja tworzona z myślą o Google Cast)

## Instalacja

**Marketplace (Home Assistant 2026.11+) lub HACS (starsze):** [otwórz repozytorium w swoim Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=MariuszTr&repository=ha-tidal-source&category=integration) albo dodaj `https://github.com/MariuszTr/ha-tidal-source` jako własne repozytorium typu *Integracja*. Pobierz i zrestartuj Home Assistant.

**Ręcznie:** skopiuj `custom_components/tidal_source` do `config/custom_components/` i zrestartuj.

## Konfiguracja

1. **Ustawienia → Urządzenia oraz usługi → Dodaj integrację** i wybierz *Tidal Native Media Source*.
2. Podaj nazwę profilu.
3. Otwórz link autoryzacyjny, zatwierdź dostęp w Tidalu i kliknij **Zatwierdź**.

Kolejne konto dodajesz w ten sam sposób.

## Akcje

| Akcja | Opis |
|---|---|
| `tidal_source.play_search` | Wyszukaj i odtwórz |
| `tidal_source.resume` | Wznów ostatnią kolejkę |
| `tidal_source.transfer_playback` | Przenieś odtwarzanie na inny głośnik |
| `tidal_source.add_to_queue` | Dodaj utwór do kolejki |
| `tidal_source.remove_from_queue` | Usuń utwór z kolejki |
| `tidal_source.move_queue_item` | Zmień kolejność w kolejce |
| `tidal_source.clear_queue` | Wyczyść kolejkę |
| `tidal_source.save_queue_as_playlist` | Zapisz kolejkę jako playlistę |
| `tidal_source.toggle_favorite` | Przełącz ulubiony dla bieżącego utworu |
| `tidal_source.add_favorite` | Dodaj bieżący utwór do Ulubionych |
| `tidal_source.remove_favorite` | Usuń bieżący utwór z Ulubionych |
| `tidal_source.library_favorite` | Zarządzaj ulubionymi utworami, albumami, playlistami, wykonawcami |
| `tidal_source.add_to_playlist` | Dodaj utwór do playlisty |
| `tidal_source.remove_from_playlist` | Usuń utwór z playlisty |
| `tidal_source.delete_playlist` | Usuń swoją playlistę |
| `tidal_source.select_account` | Wybierz konto dla odtwarzacza |
| `tidal_source.debug_cast_status` | Diagnostyka Cast |

Przykład:

```yaml
action: tidal_source.play_search
data:
  entity_id: media_player.salon
  query: Miles Davis
  search_type: artist
```

## Warto wiedzieć

- Integracja **w trakcie działania rozszerza wszystkie encje `media_player`** o kolejkę, okładki i ulubione. Aktualizacja Home Assistant lub inna integracja robiąca to samo może powodować konflikty.
- Akcje, formularze i błędy są w języku profilu. Tytuły w przeglądarce mediów zależą od języka serwera (polski, w innym razie angielski).
- Wynik `debug_cast_status` może zawierać prywatne dane, np. adresy strumieni. Przejrzyj go przed wklejeniem do zgłoszenia.
- Tokeny Home Assistant przechowuje w `.storage`. Nigdy nie publikuj tego folderu.

## Licencja

[MIT](LICENSE)
