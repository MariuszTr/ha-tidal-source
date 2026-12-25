# Tidal Native Media Source

[Polski](README.pl.md) | **English**

A Home Assistant custom integration that brings your Tidal library to the media browser and plays it on your speakers.

> **Unofficial project.** Not affiliated with or endorsed by TIDAL. It relies on the community library [tidalapi](https://github.com/EbbLabs/python-tidal), so changes on Tidal's side can break it. Use it at your own risk and in line with Tidal's terms.

## Features

- Browse playlists, favorite albums, artists, tracks and mixes
- Playback queue with next, previous, reorder and resume
- Move playback between speakers
- Manage favorites and playlists
- Multiple Tidal accounts
- English and Polish interface

## Requirements

- Home Assistant 2026.3 or newer
- An active Tidal subscription
- A media player that can play FLAC streams (designed with Google Cast in mind)

## Installation

**Marketplace (Home Assistant 2026.11+) or HACS (older):** [open this repository in your Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=MariuszTr&repository=ha-tidal-source&category=integration), or add `https://github.com/MariuszTr/ha-tidal-source` as a custom repository of type *Integration*. Download it and restart Home Assistant.

**Manual:** copy `custom_components/tidal_source` to `config/custom_components/` and restart.

## Configuration

1. Go to **Settings → Devices & services → Add integration** and pick *Tidal Native Media Source*.
2. Enter a profile name.
3. Open the authorization link, approve access in Tidal, then click **Submit**.

Repeat these steps to add another account.

## Actions

| Action | Description |
|---|---|
| `tidal_source.play_search` | Search and play |
| `tidal_source.resume` | Resume the last queue |
| `tidal_source.transfer_playback` | Move playback to another speaker |
| `tidal_source.add_to_queue` | Add a track to the queue |
| `tidal_source.remove_from_queue` | Remove a track from the queue |
| `tidal_source.move_queue_item` | Reorder the queue |
| `tidal_source.clear_queue` | Clear the queue |
| `tidal_source.save_queue_as_playlist` | Save the queue as a playlist |
| `tidal_source.toggle_favorite` | Toggle favorite for the current track |
| `tidal_source.add_favorite` | Add the current track to favorites |
| `tidal_source.remove_favorite` | Remove the current track from favorites |
| `tidal_source.library_favorite` | Manage favorite tracks, albums, playlists, artists |
| `tidal_source.add_to_playlist` | Add a track to a playlist |
| `tidal_source.remove_from_playlist` | Remove a track from a playlist |
| `tidal_source.delete_playlist` | Delete your playlist |
| `tidal_source.select_account` | Choose the account for a player |
| `tidal_source.debug_cast_status` | Cast diagnostics |

Example:

```yaml
action: tidal_source.play_search
data:
  entity_id: media_player.living_room
  query: Miles Davis
  search_type: artist
```

## Good to know

- The integration **extends every `media_player` entity at runtime** to add queue, artwork and favorites. A Home Assistant update or another integration doing the same may conflict with it.
- Actions, forms and errors follow your profile language. Media browser titles follow the server language (Polish, otherwise English).
- Output of `debug_cast_status` may contain private data such as stream URLs. Review it before posting in an issue.
- Tokens are stored by Home Assistant in `.storage`. Never publish that folder.

## License

[MIT](LICENSE)
