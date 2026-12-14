import json

import pytest
import responses
from typer.testing import CliRunner

from lastfm_export.cli.app import app
from lastfm_export.io.artist_metadata import read_collection

runner = CliRunner()
URL = "https://ws.audioscrobbler.com/2.0/"
MBID = "003b0993-8bc4-43f4-b94e-389eeb2bc634"


def run(entity, out, *args):
    return runner.invoke(
        app, ["enrich", entity + "s", "--out", str(out), "--progress", "off", *args]
    )


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("LASTFM_API_KEY", "test-key")
    monkeypatch.delenv("LASTFM_USERNAME", raising=False)


@pytest.mark.parametrize("entity", ["track", "album"])
@pytest.mark.parametrize("fmt", ["csv", "json", "ndjson"])
@responses.activate
def test_cli_collect_and_reuse_without_credentials(tmp_path, monkeypatch, entity, fmt):
    path = tmp_path / f"inputs.{fmt}"
    out = tmp_path / "collection"
    record = {
        "artist_name": "A",
        f"{entity}_name": "Name",
        f"{entity}_mbid": MBID if fmt == "json" else "",
    }
    if fmt == "csv":
        path.write_text(",".join(record) + "\n" + ",".join(record.values()) + "\n")
    else:
        path.write_text(json.dumps([record] if fmt == "json" else record))
    payload = {
        entity: {"name": "Name", "artist": {"name": "A"} if entity == "track" else "A"}
    }
    responses.get(URL, json=payload)
    result = run(entity, out, "--in", str(path))
    assert result.exit_code == 0, result.output
    assert "success=1" in result.output
    assert len(responses.calls) == 1
    params = responses.calls[0].request.params
    assert params["method"] == entity + ".getInfo"
    if fmt == "json":
        assert params["mbid"] == MBID and "artist" not in params
    else:
        assert params[entity] == "Name" and "mbid" not in params
    _, latest = read_collection(out)
    assert next(iter(latest.values())).raw_response == payload
    monkeypatch.delenv("LASTFM_API_KEY")
    reuse = run(entity, out, "--reuse")
    assert reuse.exit_code == 0 and "skipped=1" in reuse.output
    wrong = run("track" if entity == "album" else "album", out, "--reuse")
    assert wrong.exit_code == 2
    assert len(responses.calls) == 1


@pytest.mark.parametrize(
    "entity,bad",
    [
        ("track", {"mbid": MBID}),
        ("track", {"artist_mbid": MBID}),
        ("album", {"track_mbid": MBID}),
        ("album", {"timestamp_unix": 100, "track_name": "T", "mbid": MBID}),
        ("album", {"album_mbid": False}),
        ("track", {"track_mbid": "invalid"}),
        ("track", {"track_name": ""}),
    ],
)
@responses.activate
def test_cli_rejects_ambiguous_or_invalid_identity(tmp_path, entity, bad):
    path = tmp_path / "in.json"
    path.write_text(json.dumps([{"artist_name": "A", entity + "_name": "T", **bad}]))
    out = tmp_path / "run"
    result = run(entity, out, "--in", str(path))
    assert result.exit_code == 2, result.output
    assert not out.exists() and not responses.calls


@responses.activate
def test_cli_tracks_resume_keeps_explicit_operations_and_limit(tmp_path):
    path = tmp_path / "tracks.csv"
    path.write_text("artist_name,track_name\nA,T\n")
    out = tmp_path / "run"
    responses.get(URL, json={"track": {"name": "T", "artist": {"name": "A"}}})

    def interrupt(request):
        raise KeyboardInterrupt

    responses.add_callback(responses.GET, URL, callback=interrupt)
    responses.get(URL, json={"similartracks": {"track": []}})
    first = run(
        "track",
        out,
        "--in",
        str(path),
        "--operation",
        "lastfm_info",
        "--operation",
        "lastfm_similar",
        "--similar-limit",
        "5",
    )
    assert first.exit_code == 130, first.output
    resumed = run("track", out, "--resume")
    assert resumed.exit_code == 0, resumed.output
    assert "skipped=1" in resumed.output and "empty=1" in resumed.output
    assert [call.request.params["method"] for call in responses.calls] == [
        "track.getInfo",
        "track.getSimilar",
        "track.getSimilar",
    ]
    assert responses.calls[-1].request.params["limit"] == "5"


@responses.activate
def test_similarity_only_and_retry_from(tmp_path):
    path = tmp_path / "tracks.csv"
    path.write_text("artist_name,track_name\nA,T\n")
    out = tmp_path / "run"
    responses.get(URL, json={"error": 6, "message": "Invalid parameters"})
    responses.get(URL, json={"similartracks": {"track": []}})
    failed = run("track", out, "--in", str(path), "--operation", "lastfm_similar")
    assert failed.exit_code == 1 and "failed=1" in failed.output
    retry = run("track", tmp_path / "retry", "--retry-from", str(out))
    assert retry.exit_code == 0 and "empty=1" in retry.output
    assert len(responses.calls) == 2
    assert all(
        call.request.params["method"] == "track.getSimilar" for call in responses.calls
    )


@responses.activate
def test_album_rejects_similarity(tmp_path):
    path = tmp_path / "albums.csv"
    path.write_text("artist_name,album_name\nA,T\n")
    out = tmp_path / "run"
    result = run("album", out, "--in", str(path), "--operation", "lastfm_similar")
    assert result.exit_code == 2 and "lastfm_info" in result.output
    assert not out.exists() and not responses.calls
