import json
import pytest
from pathlib import Path

from typer.testing import CliRunner

from lastfm_export.cli.app import app
from lastfm_export.cli.commands_enrich import _record_to_scrobble
from lastfm_export.errors import RateLimitError
from lastfm_export.models import SpotifyTrackEnrichment
from lastfm_export.io.readers import (
    read_csv_records,
    read_json_records,
    read_ndjson_records,
)
from lastfm_export.io.sinks import csv_sink, json_sink, ndjson_sink

runner = CliRunner()


@pytest.mark.parametrize("fmt", ["ndjson", "json", "csv"])
def test_inplace_spotify_enrichment_preserves_all_input_records(
    monkeypatch, tmp_path, fmt
):
    path = tmp_path / f"input.{fmt}"
    sinks = {"ndjson": ndjson_sink, "json": json_sink, "csv": csv_sink}
    readers = {
        "ndjson": read_ndjson_records,
        "json": read_json_records,
        "csv": read_csv_records,
    }
    rows = [
        {"artist_name": "A", "track_name": f"T{i}", "timestamp_unix": i}
        for i in range(100)
    ]
    sinks[fmt](path)(rows)

    class Spotify:
        def __init__(self, **kwargs):
            pass

        def build_track_enrichment(self, **kwargs):
            return None

    monkeypatch.setattr("lastfm_export.cli.commands_enrich.SpotifyClient", Spotify)
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(path),
            "--out",
            str(path),
            "--overwrite",
            "--client-id",
            "test",
            "--client-secret",
            "test",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code == 0, result.output
    output = list(readers[fmt](path))
    assert [row["track_name"] for row in output] == [row["track_name"] for row in rows]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("fmt", ["ndjson", "json", "csv"])
def test_failed_enrichment_preserves_existing_destination(monkeypatch, tmp_path, fmt):
    source = tmp_path / "input.ndjson"
    ndjson_sink(source)(
        [
            {"artist_name": "A", "track_name": f"T{i}", "timestamp_unix": i}
            for i in range(2)
        ]
    )
    out = tmp_path / f"out.{fmt}"
    out.write_bytes(b"previous output")

    class Spotify:
        def __init__(self, **kwargs):
            self.calls = 0

        def build_track_enrichment(self, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("API failed")
            return None

    monkeypatch.setattr("lastfm_export.cli.commands_enrich.SpotifyClient", Spotify)
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(source),
            "--out",
            str(out),
            "--overwrite",
            "--client-id",
            "test",
            "--client-secret",
            "test",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code != 0
    assert out.read_bytes() == b"previous output"
    assert not list(tmp_path.glob("*.tmp"))


def test_inplace_ndjson_append_is_rejected_before_changing_input(tmp_path):
    path = tmp_path / "input.ndjson"
    path.write_text('{"artist_name":"A","track_name":"T","timestamp_unix":1}\n')
    before = path.read_bytes()
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(path),
            "--out",
            str(path),
            "--client-id",
            "test",
            "--client-secret",
            "test",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code != 0
    assert "In-place enrichment requires --overwrite" in str(result.exception)
    assert path.read_bytes() == before


@pytest.mark.parametrize("fmt", ["ndjson", "json", "csv"])
def test_csv_only_missing_preserves_existing_nested_data(monkeypatch, tmp_path, fmt):
    source = tmp_path / "input.csv"
    out = tmp_path / f"enriched.{fmt}"
    existing = {"spotify_track_id": "old-id", "raw": {"id": "old-id"}}
    lastfm_raw = {"artist": {"#text": "A"}}
    rows = [
        {
            "artist_name": "A",
            "track_name": "Existing",
            "timestamp_unix": 1,
            "raw": lastfm_raw,
            "spotify": existing,
        },
        {
            "artist_name": "A",
            "track_name": "Missing",
            "timestamp_unix": 2,
            "raw": None,
            "spotify": None,
        },
    ]
    csv_sink(source)(rows)
    calls = []

    class Spotify:
        def __init__(self, **kwargs):
            pass

        def build_track_enrichment(self, *, track_name, artist_name, album_name):
            calls.append(track_name)
            return SpotifyTrackEnrichment("new-id", None, None, None)

    monkeypatch.setattr("lastfm_export.cli.commands_enrich.SpotifyClient", Spotify)
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(source),
            "--out",
            str(out),
            "--only-missing",
            "--client-id",
            "test",
            "--client-secret",
            "test",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls == ["Missing"]
    readers = {
        "ndjson": read_ndjson_records,
        "json": read_json_records,
        "csv": read_csv_records,
    }
    output = list(readers[fmt](out))
    if fmt == "csv":
        assert json.loads(output[0]["spotify"]) == existing
        assert json.loads(output[0]["raw"]) == lastfm_raw
        assert json.loads(output[1]["spotify"])["spotify_track_id"] == "new-id"
    else:
        assert output[0]["spotify"] == existing
        assert output[0]["raw"] == lastfm_raw
        assert output[1]["spotify"]["spotify_track_id"] == "new-id"


@pytest.mark.parametrize("field", ["raw", "spotify"])
@pytest.mark.parametrize("value", ["not json", "[]", "123"])
def test_invalid_nested_csv_json_preserves_output(monkeypatch, tmp_path, field, value):
    source = tmp_path / "input.csv"
    csv_sink(source)(
        [{"artist_name": "A", "track_name": "T", "timestamp_unix": 1, field: value}]
    )
    out = tmp_path / "output.ndjson"
    out.write_bytes(b"previous output")
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(source),
            "--out",
            str(out),
            "--overwrite",
            "--client-id",
            "test",
            "--client-secret",
            "test",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code != 0
    assert field in str(result.exception)
    assert out.read_bytes() == b"previous output"


def test_record_rehydration_only_uses_explicit_raw_payloads():
    lastfm_raw = {"name": "T"}
    record = {
        "artist_name": "A",
        "track_name": "T",
        "album_name": None,
        "timestamp_unix": 1,
        "mbid": None,
        "raw": lastfm_raw,
    }

    record_without_raw = {k: v for k, v in record.items() if k != "raw"}

    assert _record_to_scrobble(record).raw == lastfm_raw
    assert _record_to_scrobble(record_without_raw).raw is None


@pytest.mark.parametrize("include_raw", [True, False])
def test_only_missing_never_seeds_or_overwrites_fresh_matches(
    monkeypatch, tmp_path, include_raw
):
    source = tmp_path / "input.ndjson"
    out = tmp_path / "output.json"
    base = dict(
        artist_name="A", track_name="Song", album_name="Album", timestamp_unix=1
    )
    legacy = dict(base, spotify={"spotify_track_id": "old", "other": "preserve"})
    legacy_raw = dict(
        base, spotify={"spotify_track_id": "wrong", "raw": {"id": "wrong"}}
    )
    ndjson_sink(source)([legacy, base, legacy_raw, base, dict(base, album_name="EP")])
    calls = []

    class Spotify:
        def __init__(self, **kwargs):
            pass

        def build_track_enrichment(self, *, track_name, artist_name, album_name):
            calls.append(album_name)
            return SpotifyTrackEnrichment(
                album_name, None, None, None, raw={"id": album_name}
            )

    monkeypatch.setattr("lastfm_export.cli.commands_enrich.SpotifyClient", Spotify)
    args = [
        "enrich",
        "spotify",
        "--in",
        str(source),
        "--out",
        str(out),
        "--only-missing",
        "--client-id",
        "test",
        "--client-secret",
        "test",
    ]
    if include_raw:
        args.append("--include-raw")
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    rows = list(read_json_records(out))
    assert rows[0] == legacy and rows[2] == legacy_raw
    assert calls == ["Album", "EP"]
    assert rows[1] == rows[3]
    assert rows[1]["spotify"]["spotify_track_id"] == "Album"
    assert rows[4]["spotify"]["spotify_track_id"] == "EP"
    if include_raw:
        assert rows[1]["spotify"]["raw"] == {"id": "Album"}
    else:
        assert "raw" not in rows[1]["spotify"]
    assert "skipped_existing=2, lookups=2, cache_hits=1" in result.output


def test_cli_enrich_spotify_reads_ndjson_and_writes_ndjson(monkeypatch, tmp_path: Path):
    in_path = tmp_path / "scrobbles.ndjson"
    out = tmp_path / "enriched.ndjson"

    in_path.write_text(
        json.dumps(
            {
                "artist_name": "A",
                "track_name": "T",
                "album_name": None,
                "timestamp_unix": 1,
                "mbid": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class _FakeSpotifyClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def build_track_enrichment(
            self, *, track_name: str, artist_name: str, album_name=None
        ):
            return SpotifyTrackEnrichment(
                spotify_track_id="sid",
                spotify_artist_id=None,
                spotify_album_id=None,
                spotify_track_url=None,
                popularity=None,
                raw={"id": "sid"},
            )

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "sec")

    monkeypatch.setattr(
        "lastfm_export.cli.commands_enrich.SpotifyClient", _FakeSpotifyClient
    )

    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(in_path),
            "--out",
            str(out),
            "--in-format",
            "ndjson",
            "--out-format",
            "ndjson",
        ],
    )
    assert result.exit_code == 0
    assert out.exists()
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["spotify"]["spotify_track_id"] == "sid"
    assert "raw" not in record["spotify"]


def test_cli_enrich_progress_on_prints_start_and_keeps_final_stats(
    monkeypatch, tmp_path: Path
):
    in_path = tmp_path / "scrobbles.ndjson"
    out = tmp_path / "enriched.ndjson"
    in_path.write_text(
        json.dumps(
            {
                "artist_name": "A",
                "track_name": "T",
                "album_name": None,
                "timestamp_unix": 1,
                "mbid": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class _FakeSpotifyClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def build_track_enrichment(
            self, *, track_name: str, artist_name: str, album_name=None
        ):
            return None

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "sec")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_enrich.SpotifyClient", _FakeSpotifyClient
    )

    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(in_path),
            "--out",
            str(out),
            "--progress",
            "on",
        ],
    )

    assert result.exit_code == 0
    assert "Starting Spotify enrichment:" in result.output
    assert "Working: 1 records processed; 1 Spotify lookups" in result.output
    assert "Spotify enrich stats: records=1" in result.output


def test_cli_enrich_spotify_can_include_raw(monkeypatch, tmp_path: Path):
    in_path = tmp_path / "scrobbles.ndjson"
    out = tmp_path / "enriched.ndjson"
    spotify_raw = {"id": "sid", "name": "T"}

    in_path.write_text(
        json.dumps(
            {
                "artist_name": "A",
                "track_name": "T",
                "album_name": None,
                "timestamp_unix": 1,
                "mbid": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class _FakeSpotifyClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def build_track_enrichment(
            self, *, track_name: str, artist_name: str, album_name=None
        ):
            return SpotifyTrackEnrichment(
                spotify_track_id="sid",
                spotify_artist_id=None,
                spotify_album_id=None,
                spotify_track_url=None,
                popularity=None,
                raw=spotify_raw,
            )

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "sec")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_enrich.SpotifyClient", _FakeSpotifyClient
    )

    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(in_path),
            "--out",
            str(out),
            "--in-format",
            "ndjson",
            "--out-format",
            "ndjson",
            "--include-raw",
        ],
    )

    assert result.exit_code == 0
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["spotify"]["raw"] == spotify_raw


@pytest.mark.parametrize("fmt", ["ndjson", "csv"])
def test_enrichment_preserves_late_fields_and_ndjson_separator(tmp_path, fmt):
    source = tmp_path / "source.ndjson"
    out = tmp_path / f"out.{fmt}"
    row = {
        "artist_name": "A",
        "track_name": "T",
        "timestamp_unix": 2,
        "spotify": {"spotify_track_id": "existing"},
    }
    later = dict(row, timestamp_unix=1, raw={"name": "T"}, extra="keep")
    ndjson_sink(source)([row, later])
    if fmt == "ndjson":
        out.write_text(json.dumps(row))
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(source),
            "--out",
            str(out),
            "--only-missing",
            "--client-id",
            "test",
            "--client-secret",
            "test",
        ],
    )
    assert result.exit_code == 0, result.output
    if fmt == "ndjson":
        assert list(read_ndjson_records(out)) == [row, row, later]
    else:
        first, last = list(read_csv_records(out))
        assert first["raw"] == first["extra"] == ""
        assert json.loads(last["raw"]) == later["raw"]
        assert last["extra"] == "keep"


def test_spotify_quota_preserves_in_place_file(monkeypatch, tmp_path):
    path = tmp_path / "history.ndjson"
    ndjson_sink(path)([dict(artist_name="A", track_name="Song", timestamp_unix=1)])
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise RateLimitError(
            "GET", "https://api.spotify.com/v1/search", 429, "Spotify quota exceeded"
        )

    monkeypatch.setattr(
        "lastfm_export.clients.spotify.SpotifyClient.build_track_enrichment", fail
    )
    result = runner.invoke(
        app,
        [
            "enrich",
            "spotify",
            "--in",
            str(path),
            "--out",
            str(path),
            "--overwrite",
            "--client-id",
            "test",
            "--client-secret",
            "test",
        ],
    )
    assert result.exit_code == 1
    assert "Spotify quota exceeded" in result.output
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".*.tmp"))
