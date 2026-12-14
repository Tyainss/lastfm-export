import pytest
import responses

from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import HttpRequestError
from lastfm_export.models import AlbumInput, TrackInput

URL = "https://ws.audioscrobbler.com/2.0/"
MBID = "003b0993-8bc4-43f4-b94e-389eeb2bc634"
TRACK = {"name": "Song", "artist": {"name": "A"}}
ALBUM = {"name": "Release", "artist": "A"}


@pytest.fixture
def client():
    return LastFMClient(api_key="private", username="unused", user_agent="tests")


@pytest.mark.parametrize("model", [TrackInput, AlbumInput])
@pytest.mark.parametrize(
    "args",
    [("", "Title"), ("A", " "), ("A", None), ("A", "T", "invalid"), ("A", "T", 10)],
)
def test_invalid_entity_input(model, args):
    with pytest.raises(ValueError):
        model(*args)


@pytest.mark.parametrize(
    "tags", [{"tag": []}, {"tag": [{"name": "rock", "url": "tag-url"}]}]
)
@responses.activate
def test_track_preserves_embedded_tags_and_sparse_fields(client, tags):
    payload = {"track": {**TRACK, "duration": "0", "toptags": tags}}
    responses.get(URL, json=payload)
    result = client.get_track_info(artist_name="A", track_name="Song")
    assert result.status == "success"
    assert result.raw_response == payload
    assert len(responses.calls) == 1
    assert responses.calls[0].request.params == {
        "artist": "A",
        "track": "Song",
        "api_key": "private",
        "method": "track.getInfo",
        "autocorrect": "0",
        "format": "json",
    }


@pytest.mark.parametrize(
    "extra",
    [
        {"tags": "", "mbid": ""},
        {
            "tags": {"tag": {"name": "pop"}},
            "tracks": {"track": {**TRACK, "duration": 169}},
        },
        {"tracks": {"track": [{**TRACK, "@attr": {"rank": 1}}]}},
    ],
)
@responses.activate
def test_album_sparse_or_singleton_fields_are_preserved(client, extra):
    payload = {"album": {**ALBUM, **extra}}
    responses.get(URL, json=payload)
    result = client.get_album_info(
        artist_name="A", album_name="Release", autocorrect=True
    )
    assert result.status == "success"
    assert result.raw_response == payload
    assert len(responses.calls) == 1
    assert responses.calls[0].request.params == {
        "artist": "A",
        "album": "Release",
        "api_key": "private",
        "method": "album.getInfo",
        "autocorrect": "1",
        "format": "json",
    }


@pytest.mark.parametrize(
    "method,kwargs,payload",
    [
        (
            "get_track_info",
            {"track_name": "T", "track_mbid": MBID},
            {"track": {**TRACK, "mbid": "another"}},
        ),
        (
            "get_similar_tracks",
            {"track_name": "T", "track_mbid": MBID},
            {"similartracks": {"track": []}},
        ),
        ("get_album_info", {"album_name": "R", "album_mbid": MBID}, {"album": ALBUM}),
    ],
)
@responses.activate
def test_typed_mbid_takes_precedence_without_name_fallback(
    client, method, kwargs, payload
):
    responses.get(URL, json=payload)
    responses.get(URL, json={"error": 6, "message": "Not found"})
    lookup = getattr(client, method)
    assert lookup(artist_name="A", **kwargs).raw_response == payload
    with pytest.raises(HttpRequestError):
        lookup(artist_name="A", **kwargs)
    assert len(responses.calls) == 2
    for call in responses.calls:
        params = call.request.params
        assert params["mbid"] == MBID
        assert not {"artist", "track", "album", "username"}.intersection(params)
        if method == "get_similar_tracks":
            assert params["limit"] == "25"


@pytest.mark.parametrize(
    "tracks",
    [[], TRACK, [{**TRACK, "match": 0.92}, {**TRACK, "name": "Other", "match": 0.31}]],
)
@responses.activate
def test_similar_tracks_preserve_order_and_empty_results(client, tracks):
    payload = {
        "similartracks": {"track": tracks, "@attr": {"artist": "A", "track": "T"}}
    }
    responses.get(URL, json=payload)
    result = client.get_similar_tracks(artist_name="A", track_name="T", limit=7)
    assert result.status == ("success" if tracks else "empty")
    assert result.raw_response == payload
    assert responses.calls[0].request.params["limit"] == "7"


@pytest.mark.parametrize("limit", [True, 0, -1, None, 1.2])
def test_bad_limit(client, limit):
    with pytest.raises(ValueError, match="positive integer"):
        client.get_similar_tracks(artist_name="A", track_name="T", limit=limit)


@pytest.mark.parametrize(
    "method,kwargs,payload",
    [
        (
            "get_album_info",
            {"album_name": "R"},
            {"album": {**ALBUM, "tracks": {"track": 42}}},
        ),
        ("get_album_info", {"album_name": "R"}, {"album": {**ALBUM, "artist": {}}}),
        ("get_track_info", {"track_name": "T"}, {"track": {"name": "T"}}),
        (
            "get_track_info",
            {"track_name": "T"},
            {"track": {**TRACK, "toptags": {"tag": [None]}}},
        ),
        ("get_similar_tracks", {"track_name": "T"}, {"similartracks": {}}),
        (
            "get_similar_tracks",
            {"track_name": "T"},
            {"similartracks": {"track": [{"name": "Song"}]}},
        ),
    ],
)
@responses.activate
def test_malformed_metadata_is_not_empty(client, method, kwargs, payload):
    responses.get(URL, json=payload)
    with pytest.raises(HttpRequestError, match="Malformed") as exc:
        getattr(client, method)(artist_name="A", **kwargs)
    assert exc.value.payload == payload
    assert exc.value.attempts == 1
