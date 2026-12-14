import json

import pytest
import responses

from lastfm_export.clients.http import HttpClient, RetryConfig
from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import CollectionError, ConfigError
from lastfm_export.io.artist_metadata import read_collection
from lastfm_export.models import AlbumInput, TrackInput
from lastfm_export.pipelines.artist_metadata import collect_artist_metadata
from lastfm_export.pipelines.metadata import (
    collect_album_metadata,
    collect_track_metadata,
)

URL = "https://ws.audioscrobbler.com/2.0/"
SONG = TrackInput("A", "Song")
RELEASE = AlbumInput("A", "Release")
TRACK = {"track": {"name": "Song", "artist": {"name": "A"}, "toptags": {"tag": []}}}
ALBUM = {"album": {"name": "Release", "artist": "A", "tags": ""}}
SIMILAR = {"similartracks": {"track": []}}
INVALID = {
    "error": 6,
    "message": "Invalid parameters - Your request is missing a required parameter",
}


@pytest.fixture
def client():
    return LastFMClient(
        api_key="private-key",
        user_agent="tests",
        http=HttpClient(
            user_agent="tests", retry=RetryConfig(max_attempts=2, backoff_base_secs=0)
        ),
    )


@pytest.mark.parametrize(
    "collect,inputs,entity,payload",
    [
        (collect_track_metadata, {"tracks": [SONG, SONG]}, "track", TRACK),
        (collect_album_metadata, {"albums": [RELEASE, RELEASE]}, "album", ALBUM),
    ],
)
@responses.activate
def test_defaults_deduplicate_exact_inputs_and_reuse_offline(
    tmp_path, client, collect, inputs, entity, payload
):
    out = tmp_path / "run"
    responses.get(URL, json=payload)
    summary = collect(out=out, lastfm=client, **inputs)
    assert summary.success == summary.total == 1
    manifest, latest = read_collection(out)
    plan = manifest["plan"]
    assert plan["input_requests"][0] == plan["input_requests"][1]
    result = next(iter(latest.values()))
    assert result.endpoint == entity + ".getInfo"
    assert result.raw_response == payload
    assert result.to_record()["input_" + entity] == plan["inputs"][0]
    assert "input_artist" not in result.to_record()
    assert "private-key" not in json.dumps([manifest, result.to_record()])
    assert collect(out=out, mode="reuse").skipped == 1
    assert len(responses.calls) == 1


@responses.activate
def test_resume_after_interrupt_keeps_only_pending_work(tmp_path, client):
    out = tmp_path / "tracks"
    responses.get(URL, json=TRACK)
    responses.get(URL, json=SIMILAR)

    def interrupt(summary):
        assert summary.remaining == 1
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect_track_metadata(
            out=out,
            lastfm=client,
            tracks=[SONG],
            operations=["lastfm_info", "lastfm_similar"],
            similar_limit=3,
            on_result=interrupt,
        )
    for change in (
        {"similar_limit": 4},
        {"tracks": [TrackInput("A", "song")]},
        {"operations": ["lastfm_info"]},
    ):
        with pytest.raises(ConfigError, match="differ"):
            collect_track_metadata(out=out, lastfm=client, mode="resume", **change)
    for wrong in (collect_album_metadata, collect_artist_metadata):
        with pytest.raises(ConfigError, match="collection type"):
            wrong(out=out, lastfm=client, mode="resume")
    resumed = collect_track_metadata(out=out, lastfm=client, mode="resume")
    assert resumed.completed and resumed.success == resumed.empty == 1
    assert resumed.attempted == resumed.skipped == 1
    assert len(responses.calls) == 2
    params = responses.calls[1].request.params
    assert params["method"] == "track.getSimilar" and params["limit"] == "3"


@pytest.mark.parametrize(
    "collect,inputs,missing,status",
    [
        (
            collect_track_metadata,
            {"tracks": [SONG, TrackInput("B", "X")]},
            "Track not found",
            200,
        ),
        (
            collect_album_metadata,
            {"albums": [RELEASE, AlbumInput("B", "X")]},
            "Album not found",
            404,
        ),
    ],
)
@responses.activate
def test_only_entity_specific_missing_message_is_not_found(
    tmp_path, client, collect, inputs, missing, status
):
    responses.get(URL, status=status, json={"error": 6, "message": missing})
    responses.get(URL, status=400, json=INVALID)
    summary = collect(out=tmp_path / "out", lastfm=client, **inputs)
    assert summary.not_found == summary.failed == 1
    assert summary.empty == 0 and len(responses.calls) == 2


@responses.activate
def test_retry_snapshot_keeps_only_failed_operation(tmp_path, client):
    out = tmp_path / "out"
    responses.get(URL, json=TRACK)
    responses.get(URL, json=INVALID)
    responses.get(URL, status=503, json={"error": 11})
    responses.get(URL, json=SIMILAR)
    collect_track_metadata(
        out=out,
        lastfm=client,
        tracks=[SONG],
        operations=["lastfm_info", "lastfm_similar"],
    )
    before = (out / "results.ndjson").read_bytes()
    for kwargs in (
        {"mode": "reuse", "out": out},
        {"out": tmp_path / "wrong", "retry_from": out},
    ):
        with pytest.raises(ConfigError, match="collection type"):
            collect_album_metadata(**kwargs)
    retry = tmp_path / "retry"
    result = collect_track_metadata(out=retry, lastfm=client, retry_from=out)
    assert result.total == result.empty == 1
    assert collect_track_metadata(out=retry, mode="reuse").total == 1
    assert (out / "results.ndjson").read_bytes() == before
    _, latest = read_collection(retry)
    value = next(iter(latest.values()))
    assert value.endpoint == "track.getSimilar" and value.wire_attempts == 2
    assert len(responses.calls) == 4


@responses.activate
def test_pro_denial_stops_album_batch_and_retry_records_both_attempts(tmp_path, client):
    responses.get(URL, status=403, json={"error": 33, "message": "Pro Required"})
    out = tmp_path / "out"
    with pytest.raises(CollectionError, match="Pro subscription"):
        collect_album_metadata(
            out=out, lastfm=client, albums=[RELEASE, AlbumInput("B", "Release")]
        )
    assert len(responses.calls) == 1
    responses.get(URL, json=ALBUM)
    resumed = collect_album_metadata(
        out=out, lastfm=client, mode="resume", retry_failed=True
    )
    assert resumed.success == 2 and resumed.failed == 0
    rows = [
        json.loads(line) for line in (out / "results.ndjson").read_bytes().splitlines()
    ]
    assert [row["attempt"] for row in rows] == [1, 2, 1]
    assert [row["status"] for row in rows] == ["failed", "success", "success"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tracks": [RELEASE]},
        {"tracks": [SONG], "operations": ["lastfm_tags"]},
        {"tracks": [SONG], "operations": ["musicbrainz_search"]},
        {"tracks": [SONG], "similar_limit": False},
        {"tracks": []},
    ],
)
def test_invalid_plan_creates_no_collection(tmp_path, client, kwargs):
    out = tmp_path / "bad"
    with pytest.raises(ConfigError):
        collect_track_metadata(out=out, lastfm=client, **kwargs)
    assert not out.exists()


@responses.activate
def test_corrupt_track_input_rejected_before_resume(tmp_path, client):
    out = tmp_path / "out"
    responses.get(URL, json=TRACK)

    def interrupt(summary):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect_track_metadata(
            out=out, lastfm=client, tracks=[SONG], on_result=interrupt
        )
    log = out / "results.ndjson"
    row = json.loads(log.read_bytes())
    row["input_track"]["track_name"] = "Changed"
    log.write_text(json.dumps(row) + "\n")
    with pytest.raises(CollectionError, match="differs"):
        collect_track_metadata(out=out, lastfm=client, mode="resume")
    assert len(responses.calls) == 1
