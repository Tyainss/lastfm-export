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


@pytest.mark.parametrize("kind", ["artist", "track", "album"])
@pytest.mark.parametrize("fmt", READERS)
@responses.activate
def test_ranking_snapshot(tmp_path, kind, fmt):
    out = tmp_path / f"snapshot.{fmt}"
    command = f"top-{kind}s"
    row = {**TRACK, "playcount": "5", "@attr": {"rank": "1"}}

    def page(rows):
        return {
            f"top{kind}s": {
                kind: rows,
                "@attr": {"total": str(len(rows)), "totalPages": "1"},
            }
        }

    responses.get(URL, json=page([row]))
    args = ["--period", "3month", "--include-raw"]
    result = run(command, out, *args)
    assert result.exit_code == 0, result.output
    params = responses.calls[0].request.params
    assert params["period"] == "3month"
    assert params["limit"] == "500"
    assert params["method"] == f"user.getTop{kind.title()}s"
    (record,) = READERS[fmt](out)
    assert record["period"] == "3month"
    assert record[kind + "_name"] == "Song"
    assert str(record["playcount"]) == "5"
    assert str(record["rank"]) == "1"
    assert (json.loads(record["raw"]) if fmt == "csv" else record["raw"]) == row
    assert run(command, out).exit_code != 0
    assert len(responses.calls) == 1
    if fmt == "csv":
        responses.get(URL, json=page([]))
        assert run(command, out, *args, "--overwrite").exit_code == 0
        with out.open() as stream:
            assert list(csv.reader(stream)) == [list(record)]


@responses.activate
def test_ranking_invalid_period_and_failed_page_preserve_snapshot(tmp_path):
    out = tmp_path / "top.json"
    out.write_text("old")
    args = ["top-tracks", out, "--overwrite"]
    assert run(*args, "--period", "weekly").exit_code != 0
    assert not responses.calls
    responses.get(
        URL,
        json={
            "toptracks": {
                "track": [{**TRACK, "playcount": "2"}],
                "@attr": {"total": "3", "totalPages": "3"},
            }
        },
    )
    responses.get(URL, json={"error": 6, "message": "no such page"})
    assert run(*args, "--page-size", "1", "--limit", "2").exit_code != 0
    assert len(responses.calls) == 2
    assert responses.calls[0].request.params["limit"] == "1"
    assert out.read_text() == "old"


@pytest.mark.parametrize("kind", ["artist", "track", "album"])
@responses.activate
def test_ranking_integrity_protects_snapshot_and_warn_retains_rows(tmp_path, kind):
    out = tmp_path / "snapshot.json"
    out.write_text("original")
    command = f"top-{kind}s"
    args = ["--overwrite", "--include-raw", "--page-size", "2"]
    rows = [
        {**TRACK, "name": name, "playcount": "1", "@attr": {"rank": str(rank)}}
        for rank, name in enumerate("ABCA", 1)
    ]
    for policy in ([], ["--integrity-policy", "warn"]):
        for page in (1, 2):
            responses.get(
                URL,
                json={
                    f"top{kind}s": {
                        kind: rows[2 * (page - 1) : 2 * page],
                        "@attr": {"page": str(page), "total": "4", "totalPages": "2"},
                    }
                },
            )
        result = run(command, out, *args, *policy)
        assert "pages 1 and 2, rows 1 and 4" in result.stderr
        if not policy:
            assert result.exit_code == 1
            assert "Saved" not in result.output
            assert out.read_text() == "original"
        else:
            assert result.exit_code == 0
            assert "Warning" in result.stderr
            assert [r["raw"] for r in read_json_records(out)] == rows


@responses.activate
def test_ranking_warn_still_rejects_incomplete_response(tmp_path):
    out = tmp_path / "snapshot.json"
    responses.get(
        URL,
        json={
            "topartists": {
                "artist": [{"name": "A", "playcount": "1"}],
                "@attr": {"total": "2", "totalPages": "1"},
            }
        },
    )
    result = run("top-artists", out, "--integrity-policy", "warn")
    assert result.exit_code == 1
    assert not out.exists()


@pytest.mark.parametrize("valid", [True, False])
@responses.activate
def test_ranking_snapshot_only_publishes_validated_recovery(tmp_path, valid):
    out = tmp_path / "artists.json"
    out.write_text("original")
    for page, size, names in [
        (1, 4, "ABCD"),
        (2, 4, "EFKL"),
        (3, 4, "IJKL"),
        (2, 6, "GHIJKL" if valid else "GHXJKL"),
    ]:
        rows = [
            {
                "name": name,
                "playcount": "2" if rank <= 6 else "1",
                "@attr": {"rank": str(rank)},
            }
            for rank, name in enumerate(names, (page - 1) * size + 1)
        ]
        responses.get(
            URL,
            json={
                "topartists": {
                    "artist": rows,
                    "@attr": {
                        "page": page,
                        "perPage": size,
                        "total": 12,
                        "totalPages": 12 // size,
                    },
                }
            },
        )
    result = run("top-artists", out, "--page-size", "4", "--overwrite", "--include-raw")
    assert len(responses.calls) == 4
    if valid:
        assert result.exit_code == 0
        assert "Replaced ranks 7 to 8" in result.stderr
        assert [r["raw"]["name"] for r in read_json_records(out)] == list(
            "ABCDEFGHIJKL"
        )
    else:
        assert result.exit_code == 1
        assert out.read_text() == "original"
