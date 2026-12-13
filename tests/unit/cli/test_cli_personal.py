import csv
import json

import pytest
import responses
from typer.testing import CliRunner

from lastfm_export.cli.app import app
from lastfm_export.io import read_csv_records, read_json_records, read_ndjson_records

URL = "https://ws.audioscrobbler.com/2.0/"
READERS = {
    "csv": read_csv_records,
    "json": read_json_records,
    "ndjson": read_ndjson_records,
}
TRACK = {
    "name": "Song",
    "artist": {"name": "Artist", "mbid": "a", "url": "artist"},
    "mbid": "",
    "url": "song",
}
USER = {"name": "Listener", "playcount": "0"}


def loved(items):
    return {
        "lovedtracks": {
            "track": items,
            "@attr": {"total": str(len(items)), "totalPages": "1"},
        }
    }


def run(command, out, *args):
    return CliRunner().invoke(
        app,
        [command, "export", "--out", str(out), *args],
        env={"LASTFM_API_KEY": "test", "LASTFM_USERNAME": "listener"},
    )


@pytest.mark.parametrize("fmt", READERS)
@pytest.mark.parametrize("command", ["profile", "loved-tracks"])
@responses.activate
def test_snapshot(tmp_path, fmt, command):
    out = tmp_path / f"snapshot.{fmt}"
    out.write_text("old")
    assert run(command, out).exit_code != 0
    assert not responses.calls
    profile = command == "profile"
    responses.get(URL, json={"user": USER} if profile else loved([TRACK]))
    result = run(command, out, "--overwrite", "--include-raw")
    assert result.exit_code == 0, result.output
    (row,) = READERS[fmt](out)
    raw = row.pop("raw")
    assert (json.loads(raw) if fmt == "csv" else raw) == (USER if profile else TRACK)
    if profile:
        assert str(row["playcount"]) == "0"
    else:
        assert row["loved_at_unix"] in ("", None)
        assert row["artist_mbid"] == "a"
        assert row["track_url"] == "song"


@pytest.mark.parametrize("raw", [True, False])
@responses.activate
def test_empty_csv_matches_populated_header(tmp_path, raw):
    out = tmp_path / "tracks.csv"
    args = ["--include-raw"] if raw else []
    for items in ([TRACK], []):
        responses.get(URL, json=loved(items))
        result = run("loved-tracks", out, "--overwrite", *args)
        assert result.exit_code == 0, result.output
        with out.open() as stream:
            rows = list(csv.reader(stream))
        if items:
            header = rows[0]
            assert "loved_at_unix" in header
            assert ("raw" in header) == raw
        else:
            assert rows == [header]


@responses.activate
def test_failed_second_page_preserves_snapshot(tmp_path):
    out = tmp_path / "tracks.ndjson"
    out.write_text("old")
    data = loved([TRACK])
    data["lovedtracks"]["@attr"].update(total="2", totalPages="2")
    responses.get(URL, json=data)
    responses.get(URL, json={"error": 6, "message": "no such page"})
    assert (
        run(
            "loved-tracks", out, "--overwrite", "--page-size", "1", "--limit", "2"
        ).exit_code
        != 0
    )
    assert len(responses.calls) == 2
    assert out.read_text() == "old"
