# Broadcast Atlas for TVheadend

[How to contribute](CONTRIBUTING.md)

One small Python 3.9+ program using only the Python standard library — no extra
packages, no self-updater, MIT licensed. Read `broadcast_atlas.py` first: it is
one file.

It gives TVheadend three things:

1. **Channels** (`playlist`): reads a Broadcast Atlas playlist (or any HTTP/HTTPS
   M3U playlist you choose) and wraps each stream as a local `pipe://` +
   `/usr/bin/ffmpeg` copy command to MPEG-TS (Service ID 1), never re-encoding.
   It selects the best picture and one audio track, keeping fMP4 HLS streams
   working in TVheadend without downloading every picture quality at once.
   `--direct` leaves stream addresses unwrapped.
2. **TV guide** (`guide` / `tv_grab_broadcastatlas`): answers as a standard
   XMLTV `tv_grab_` program and outputs Broadcast Atlas's guide filtered down to
   only the channels in your chosen playlist.
3. **Open TV ratings** (`report` and `check`, optional and **off by default**):
   checks TVheadend once a minute and once an hour reports whole minutes of live
   channel viewing to <https://broadcastatlas.com/ratings>.

Full walkthrough for Linux and `linuxserver/tvheadend` Docker:
<https://broadcastatlas.com/tvheadend>

## Before you start

- **Pick one country at a time**, not every channel in the world. Start with a
  television-only list such as `https://broadcastatlas.com/api/export.m3u?country=US&type=television`
  (change `US` to any two-letter country code).
- Other playlist choices for `setup --playlist`:
  - Every TV channel in the world: `https://broadcastatlas.com/api/export.m3u?type=television`
    (about 7,300). TVheadend tests each one first, so the first scan can take most of a day.
  - Broadcasters' own streams only: `https://broadcastatlas.com/official.m3u`
    (about 1,100).
  - One country's radio only: `https://broadcastatlas.com/api/export.m3u?country=US&type=radio`
    (about 10,000 stations for the US; change `US` for another country).
    Radio counts in the ratings too, from version 1.0.1 of the program.
- Keep `broadcast_atlas.py` and its settings file in paths **without spaces,
  quotes or backslashes** (TVheadend's `pipe://` parser splits on spaces).
- Keep `ffmpeg` and `python3` installed on the TVheadend machine (both are
  already inside `lscr.io/linuxserver/tvheadend`).
- If you turn ratings reporting on, create a **separate TVheadend account**
  allowed only from `127.0.0.1` (`127.0.0.1/32`). TVheadend requires
  **administrator rights** on that account to read `/api/status/subscriptions`.

## Commands

### `setup`

Saves an owner-only (`0600`) settings file and prints the exact lines to paste
into TVheadend. If you give `--username`, your TVheadend password is read at a
hidden terminal prompt — never pass a password on the command line, and it is
never printed or logged.

Channels and TV guide only (reporting stays off):

```sh
python3 /opt/broadcast-atlas/broadcast_atlas.py setup \
  --playlist 'https://broadcastatlas.com/api/export.m3u?country=US&type=television'
```

Turn reporting on in **test mode** first (stored as test, never counted):

```sh
python3 /opt/broadcast-atlas/broadcast_atlas.py setup \
  --playlist 'https://broadcastatlas.com/api/export.m3u?country=US&type=television' \
  --tvheadend http://127.0.0.1:9981 \
  --username broadcastatlas \
  --reporting on \
  --test-mode on
```

Switch from test mode to live counting once `check` looks right:

```sh
python3 /opt/broadcast-atlas/broadcast_atlas.py setup --reporting on --test-mode off
```

Turn reporting off at any time (also deletes the saved report key and any unsent
minutes):

```sh
python3 /opt/broadcast-atlas/broadcast_atlas.py setup --reporting off
```

### `playlist`

Prints the wrapped M3U playlist for TVheadend's **IPTV Automatic Network** URL
(`setup` prints the full `pipe://...` line to paste). Unsafe stream addresses
(spaces, quotes, backslashes, `file://`, `pipe://`, leading dashes, credentials,
control characters) are skipped and counted on standard error. Only
`http,https,tcp,tls` inputs are enabled in `ffmpeg`.

Beside **Maximum # input streams** (for example `2`, to limit background scans),
set **Re-fetch period (mins)** to **1440** (once a day; the lists are rebuilt
daily). Do not leave it at `0`: TVheadend may run the playlist program every minute.

### `guide` (or `tv_grab_broadcastatlas`)

Link `broadcast_atlas.py` into `PATH` as `tv_grab_broadcastatlas` so TVheadend
discovers it under **Configuration > Channel / EPG > EPG Grabber Modules**:

```sh
ln -sf /opt/broadcast-atlas/broadcast_atlas.py /usr/local/bin/tv_grab_broadcastatlas
```

Supports `--description`, `--version`, `--capabilities` (`baseline`), `--quiet`
and `--output`.

Map your channels first (**Services > Map services**). Enable the Broadcast Atlas
module and save, then press **Re-run Internal EPG Grabbers**. The first run only
introduces the guide channels to TVheadend and shows no programs. Once it finishes,
press it a second time to load the listings. After a restart, TVheadend waits about
two minutes before the first run. Without the second run, listings arrive at the
next scheduled run.

### `check`

Tests the TVheadend sign-in, counts how many channels map cleanly to a
Broadcast Atlas / iptv-org channel ID through their mux `iptv_epgid`, shows what
a finished-hour report would look like, and **sends nothing**.

The `tvg-id` in Broadcast Atlas playlists works as it is, including UUIDs for
radio stations and other channels without an iptv-org ID. The kit sends UUIDs
from your other playlists too; they may not belong to Broadcast Atlas. The
server drops unknown or non-public channels and returns only a dropped count.

```sh
python3 /opt/broadcast-atlas/broadcast_atlas.py check
```

### `report`

Runs quietly in the background, checks TVheadend once a minute, and once an hour
sends the finished hour to `POST https://broadcastatlas.com/api/v1/report`.

- **What is counted**: whole minutes a connected viewer's channel stream is
  actually sending bytes (`total_out` grew since the previous check, without
  relying on TVheadend's translated `state` word). Recordings, guide grabs, mux
  scans and service tests are ignored. Channel names that match more than one ID
  or no reportable ID are skipped and only counted locally as unmatched. Note:
  TVheadend cannot tell whether a client has paused while still pulling data;
  if the player stops reading bytes, counting stops on the next check.
- **What is sent**: channel IDs, whole minutes, the finished period's UTC start
  and end, `tvheadend-broadcastatlas` and its version, and the random report key
  issued by Broadcast Atlas. No user names, passwords, IP or device addresses,
  titles, recordings or stream URLs.
- **Limits and retries**: never updates itself; contacts only your TVheadend
  server, `broadcastatlas.com` and your chosen playlist origin (cross-origin
  redirects and proxy variables are ignored). No retry loops; respects
  `Retry-After` and server refusals; unsent hours expire after 48 hours.

## Running the tests

```sh
python3 -B -m unittest discover -v
```
