from typing import Any, Dict, List

import pytest
import responses

from lastfm_export.clients.http import JsonResponse
from lastfm_export.clients.spotify import SpotifyClient
from lastfm_export.errors import HttpRequestError, RateLimitError
from lastfm_export.models import SpotifyTrackEnrichment


class _FakeTokenResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if not (200 <= self.status_code <= 299):
            raise RuntimeError("bad status")

    def json(self) -> Dict[str, Any]:
        return self._payload


class _FakeHttp:
    def __init__(self, responses: List[Dict[str, Any]]) -> None:
        self._responses = responses
        self.calls: List[Dict[str, Any]] = []

    def get_response(
        self, url: str, *, params=None, headers=None, **kwargs
    ) -> JsonResponse:
        self.calls.append({"url": url, "params": params, "headers": headers})
        if not self._responses:
            raise AssertionError("No more fake responses configured")
        return JsonResponse(self._responses.pop(0), 200, 1)


def test_search_track_first_sets_bearer_header(monkeypatch):
    http = _FakeHttp(
        [
            {
                "tracks": {
                    "items": [
                        {
                            "id": "t1",
                            "artists": [{"id": "a1"}],
                            "album": {"id": "al1"},
                            "external_urls": {"spotify": "u"},
                        }
                    ]
                }
            }
        ]
    )

    client = SpotifyClient(
        client_id="id", client_secret="sec", user_agent="ua", http=http
    )

    monkeypatch.setattr(
        client._token_session,
        "post",
        lambda *args, **kwargs: _FakeTokenResponse(
            {"access_token": "TOKEN", "expires_in": 3600}
        ),
    )

    item = client.search_track_first(track_name="Song", artist_name="Artist")
    assert item is not None

    assert len(http.calls) == 1
    auth = http.calls[0]["headers"]["Authorization"]
    assert auth == "Bearer TOKEN"


def test_token_is_cached(monkeypatch):
    http = _FakeHttp(
        [
            {"tracks": {"items": [{"id": "t1"}]}},
            {"tracks": {"items": [{"id": "t2"}]}},
        ]
    )
    client = SpotifyClient(
        client_id="id", client_secret="sec", user_agent="ua", http=http
    )

    post_calls = {"n": 0}

    def fake_post(*args, **kwargs):
        post_calls["n"] += 1
        return _FakeTokenResponse({"access_token": "TOKEN", "expires_in": 3600})

    monkeypatch.setattr(client._token_session, "post", fake_post)

    _ = client.search_track_first(track_name="Song1", artist_name="Artist")
    _ = client.search_track_first(track_name="Song2", artist_name="Artist")

    assert post_calls["n"] == 1


def test_build_track_enrichment_maps_fields(monkeypatch):
    http = _FakeHttp(
        [
            {
                "tracks": {
                    "items": [
                        {
                            "id": "track_id",
                            "name": "Song",
                            "artists": [{"id": "artist_id", "name": "Artist"}],
                            "album": {"id": "album_id"},
                            "external_urls": {
                                "spotify": "https://open.spotify.com/track/track_id"
                            },
                            "popularity": 42,
                        }
                    ]
                }
            }
        ]
    )

    client = SpotifyClient(
        client_id="id", client_secret="sec", user_agent="ua", http=http
    )
    monkeypatch.setattr(
        client._token_session,
        "post",
        lambda *args, **kwargs: _FakeTokenResponse(
            {"access_token": "TOKEN", "expires_in": 3600}
        ),
    )

    enr = client.build_track_enrichment(track_name="Song", artist_name="Artist")
    assert isinstance(enr, SpotifyTrackEnrichment)
    assert enr.spotify_track_id == "track_id"
    assert enr.spotify_artist_id == "artist_id"
    assert enr.spotify_album_id == "album_id"
    assert enr.spotify_track_url == "https://open.spotify.com/track/track_id"
    assert enr.popularity == 42


def test_clean_artist_name_basic_cases():
    # internal helper, but behavior matters for consistent search queries
    assert SpotifyClient._clean_artist_name("Artist feat. Someone") == "Artist"
    assert SpotifyClient._clean_artist_name("Artist Ft. Someone") == "Artist"
    assert SpotifyClient._clean_artist_name("Artist [Live]") == "Artist"
    assert SpotifyClient._clean_artist_name("Artist X Other") == "Artist"
    assert SpotifyClient._clean_artist_name("Artist") == "Artist"


def _track(title, album="Album", artist="Artist"):
    return {
        "id": album,
        "name": title,
        "artists": [{"name": artist, "id": "a"}],
        "album": {"name": album, "id": album},
    }


def _spotify(payload):
    client = SpotifyClient(
        client_id="id", client_secret="sec", user_agent="ua", http=_FakeHttp([payload])
    )
    client._token = "TOKEN"
    client._token_expiry_unix = float("inf")
    return client


@pytest.mark.parametrize(
    "release,expected",
    [
        ("Album", "Album"),
        ("Song (Radio Edit)", "Song (Radio Edit) [feat. Guest]"),
        (None, "Album"),
    ],
)
def test_select_release_from_one_search(release, expected):
    edit = _track("Song (Radio Edit) [feat. Guest]", "Song (Radio Edit) [feat. Guest]")
    album = _track("Song (feat. Guest)")
    client = _spotify({"tracks": {"items": [edit, album]}})
    result = client.build_track_enrichment(
        track_name="Song", artist_name="Artist", album_name=release
    )
    assert result.spotify_track_id == expected
    assert result.raw == (album if expected == "Album" else edit)
    assert len(client.http.calls) == 1
    assert client.http.calls[0]["params"]["limit"] == 5


def test_prefer_album_and_assign_requested_credit():
    item = _track("Song (ft. Guest)", "EP")
    item["artists"].append({"name": "Guest", "id": "guest-id"})
    client = _spotify({"tracks": {"items": [_track("Song", artist="Guest"), item]}})
    result = client.build_track_enrichment(
        track_name=" song ", artist_name="GUEST", album_name=" ep "
    )
    assert result.spotify_artist_id == "guest-id"
    assert result.raw == item


@pytest.mark.parametrize(
    "track",
    [
        _track("Wrong"),
        _track("Song", artist="Other"),
        _track("Song - Live"),
        _track("Song (Radio Edit)"),
        _track("Song - Remix"),
        _track("Song (Taylor's Version)"),
        _track("Song - Remastered 2009"),
        _track("Song - Acoustic"),
    ],
)
def test_reject_unrelated_or_different_version_even_on_same_album(track):
    client = _spotify({"tracks": {"items": [track]}})
    assert (
        client.build_track_enrichment(
            track_name="Song", artist_name="Artist", album_name="Album"
        )
        is None
    )


def test_version_and_spotify_order_preserved():
    wanted = _track("Song (Taylor\u2019s Version)", "EP")
    client = _spotify(
        {
            "tracks": {
                "items": [
                    _track("Song"),
                    wanted,
                    _track("Song (Taylor's Version)", "Other"),
                ]
            }
        }
    )
    assert (
        client.build_track_enrichment(
            track_name="Song (Taylor's Version)", artist_name="Artist"
        ).raw
        == wanted
    )


def test_empty_search_is_a_miss():
    client = _spotify({"tracks": {"items": []}})
    assert (
        client.build_track_enrichment(track_name="Song", artist_name="Artist") is None
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        None,
        {"tracks": {}},
        {"tracks": {"items": None}},
        {"tracks": {"items": [None]}},
        {"tracks": {"items": [{}]}},
        {"tracks": {"items": [dict(_track("Song"), artists=[])]}},
    ],
)
def test_malformed_response_is_not_a_miss(payload):
    client = _spotify(payload)
    with pytest.raises(HttpRequestError, match="Malformed Spotify"):
        client.build_track_enrichment(track_name="Song", artist_name="Artist")


def test_missing_requested_radio_edit_does_not_fall_back_to_album_cut():
    client = _spotify({"tracks": {"items": [_track("Song")]}})
    assert (
        client.build_track_enrichment(
            track_name="Song", artist_name="Artist", album_name="Song (Radio Edit)"
        )
        is None
    )


@pytest.mark.parametrize(
    "reason,wait,message",
    [
        ("QUOTA_EXCEEDED", "86400", "quota exceeded"),
        ("QUOTA_EXCEEDED", "3", "quota exceeded"),
        ("QUOTA_EXCEEDED", None, "quota exceeded"),
        (None, "3600", "Retry after 3600 seconds"),
    ],
)
@responses.activate
def test_spotify_stops_on_quota_or_excessive_wait(monkeypatch, reason, wait, message):
    client = SpotifyClient(client_id="id", client_secret="sec", user_agent="ua")
    monkeypatch.setattr(client, "_ensure_token", lambda: "secret-token")
    monkeypatch.setattr("time.sleep", lambda delay: pytest.fail("unexpected retry"))
    error = {"status": 429, "message": "Too many requests"}
    if reason:
        error["reason"] = reason
    responses.get(
        client.base_url + "/search",
        status=429,
        json={"error": error},
        headers={"Retry-After": wait} if wait else {},
    )
    with pytest.raises(RateLimitError, match=message) as exc:
        client.build_track_enrichment(track_name="Song", artist_name="Artist")
    assert len(responses.calls) == exc.value.attempts == 1
    assert not exc.value.retryable
    assert exc.value.status_code == 429
    assert "secret-token" not in str(exc.value)


@responses.activate
def test_spotify_retries_at_allowed_delay(monkeypatch):
    client = SpotifyClient(
        client_id="id", client_secret="sec", user_agent="ua", max_retry_after_secs=3
    )
    monkeypatch.setattr(client, "_ensure_token", lambda: "token")
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    responses.get(
        client.base_url + "/search",
        status=429,
        body="Rate limited",
        headers={"Retry-After": "3"},
    )
    responses.get(
        client.base_url + "/search", json={"tracks": {"items": [_track("Song")]}}
    )
    assert (
        client.build_track_enrichment(
            track_name="Song", artist_name="Artist"
        ).spotify_track_id
        == "Album"
    )
    assert delays == [3]
    assert len(responses.calls) == 2
