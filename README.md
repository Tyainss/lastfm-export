# lastfm-export

[![PyPI](https://img.shields.io/pypi/v/lastfm-export)](https://pypi.org/project/lastfm-export/)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2FTyainss%2Flastfm-export%2Fmain%2Fpyproject.toml)](https://pypi.org/project/lastfm-export/)
[![CI](https://github.com/Tyainss/lastfm-export/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tyainss/lastfm-export/actions/workflows/ci.yml)

Export your **Last.fm** listening history and collect music information for your own analysis.

- Save your scrobbles (and more) as CSV, JSON or NDJSON.
- Collect track, album and artist information from Last.fm, plus artist details from MusicBrainz.
- Add Spotify track information to an existing export.

Use it from the command line or in Python.

## Quick Start

### 1. Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) if you don't already have it. It takes care of Python and the package installation for you.

**Windows (PowerShell):**

```powershell
winget install --id=astral-sh.uv -e
```

**macOS / Linux (Terminal):**

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then install the tool (reopen your terminal if `uv` isn't found):

```bash
uv tool install lastfm-export
```

### 2. Configure

You'll need a [Last.fm API key](https://www.last.fm/api/account/create). The account that owns the key needs an active [Last.fm Pro subscription](https://support.last.fm/t/api-update-pro-will-not-be-required-to-use-scrobbling-methods/121188).

Run the commands below with your API key and Last.fm username.

**Windows (PowerShell):**

```powershell
$env:LASTFM_API_KEY = "your-api-key"
$env:LASTFM_USERNAME = "your-username"
```

**macOS / Linux:**

```bash
export LASTFM_API_KEY="your-api-key"
export LASTFM_USERNAME="your-username"
```

### 3. Export your listening history

In the same terminal, run:

```bash
lastfm-export scrobbles export --out scrobbles.csv
```

You'll find `scrobbles.csv` in your current folder, ready to open in Excel or any spreadsheet application.

Run the same command again to add new scrobbles to your existing export. Repeat step 2 if you've opened a new terminal.

## Export options

Use `.csv`, `.json` or `.ndjson` to choose the file format. Add `--include-raw` to keep the original data from Last.fm.

To export a particular date range (both dates included, in UTC):

```bash
lastfm-export scrobbles export --out july.csv --from 2026-07-01 --to 2026-07-31
```

To include changes to older scrobbles, choose a new filename and export your history again.

Want to see which songs you marked as loved?

```bash
lastfm-export loved-tracks export --out loved_tracks.csv
```

Want to see your top 50 songs from the last month?

```bash
lastfm-export top-tracks export --period 1month --limit 50 --out top_tracks.csv
```

You can also use `top-artists` or `top-albums`.

## Collect music information

Collect Last.fm tags and similar artists for a list of names. Only `LASTFM_API_KEY` is needed.

Create `artists.json`:

```json
[
  {"artist_name": "Radiohead"},
  {"artist_name": "Portishead"}
]
```

```bash
lastfm-export enrich artists --in artists.json --out artist_metadata
```

Results are saved in `artist_metadata/results.ndjson`, including the original API responses. Input can also be CSV or NDJSON.

To continue an interrupted collection:

```bash
lastfm-export enrich artists --out artist_metadata --resume
```

Add `--retry-failed` to retry failed requests. Use a new output folder to refresh completed results.

### Tracks and albums

For tracks, create `tracks.csv` with columns `artist_name,track_name`. For albums, use `artist_name,album_name` in `albums.csv`.

```bash
lastfm-export enrich tracks --in tracks.csv --out track_metadata
lastfm-export enrich albums --in albums.csv --out album_metadata
```

Both include tags when available. To collect similar tracks too, add `--operation lastfm_info --operation lastfm_similar` to the tracks command.

### MusicBrainz (optional)

Collect artist genres, tags, country and other details. Identify your application with a name, version and contact email or URL:

```bash
export MUSICBRAINZ_USER_AGENT="my-music-app/1.0 (you@example.com)"
lastfm-export enrich artists --in artists.json --out artist_search --operation musicbrainz_search
```

To collect details for a match, add its MusicBrainz artist ID as `mbid` in the input record and use `--operation musicbrainz_lookup` with a new output folder.

## Add Spotify information

Create an app in the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and set its credentials:

```bash
export SPOTIFY_CLIENT_ID="your-client-id"
export SPOTIFY_CLIENT_SECRET="your-client-secret"
```

```bash
lastfm-export enrich spotify --in scrobbles.csv --out scrobbles_spotify.csv
```

Spotify matches are best guesses. Use `--only-missing` to keep existing matches and look up only the gaps.

## Use from Python

Add the package to your project:

```bash
uv add lastfm-export
```

With your API key and username set up as in step 2, you can print the songs you listened to over the last seven days:

```python
import os
import time

from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.pipelines.scrobble_windows import iter_verified_scrobble_windows

lastfm = LastFMClient(
    api_key=os.environ["LASTFM_API_KEY"],
    username=os.environ["LASTFM_USERNAME"],
    user_agent="my-music-app",
)

now = int(time.time())
week_ago = now - 7 * 24 * 60 * 60

for day in iter_verified_scrobble_windows(
    lastfm=lastfm, from_unix=week_ago, to_unix=now, period="day"
):
    for listen in day.scrobbles:
        print(f"{listen.artist_name} - {listen.track_name}")
```

Using the same client, collect artist information:

```python
from pathlib import Path

from lastfm_export.models import ArtistInput
from lastfm_export.pipelines.artist_metadata import collect_artist_metadata

summary = collect_artist_metadata(
    artists=[ArtistInput("Portishead")],
    lastfm=lastfm,
    out=Path("artist_metadata"),
)
print(summary)
```

## Help and contributing

Use `lastfm-export --help` or add `--help` to any command to see its options.

If Last.fm says your listening history is private, check that **Hide recent listening information** is disabled in your [privacy settings](https://www.last.fm/settings/privacy).

If the export stops because it couldn't verify your scrobbles, your existing file is safe. Try running the same command again.

If you have any questions or suggestions, feel free to [open an issue](https://github.com/Tyainss/lastfm-export/issues)!

For development setup and contribution guidelines, see [CONTRIBUTING.md](https://github.com/Tyainss/lastfm-export/blob/main/CONTRIBUTING.md).

## License

[MIT](https://github.com/Tyainss/lastfm-export/blob/main/LICENSE).
