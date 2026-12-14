import base64
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

import requests

from lastfm_export.clients.http import HttpClient, JsonResponse, RetryConfig
from lastfm_export.errors import HttpRequestError, RateLimitError
from lastfm_export.models import SpotifyTrackEnrichment

logger = logging.getLogger(__name__)


def _spotify_api_error(response: JsonResponse) -> RateLimitError | None:
    if response.status_code == 429 and isinstance(response.payload, dict):
        error = response.payload.get("error")
        if isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED":
            return RateLimitError(
                "GET", "", message="Spotify quota exceeded (429)", retryable=False
            )
    return None


def _normalize(value: str) -> str:
    return " ".join(value.split()).casefold().replace("\u2019", "'")


def _without_feature(title: str) -> str:
    # Remove only a trailing credit. Keep version labels like (Live) or - Remix.
    return re.sub(
        r"\s+(?:\((?:feat|ft)\. [^()]+\)|\[(?:feat|ft)\. [^\[\]]+\])$", "", title
    )


def _select_track(
    items: list[dict[str, Any]], artist: str, title: str, album: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    album = _without_feature(album)
    # A single's release name may explicitly identify an edit omitted from
    # the scrobbled title. Never substitute the album cut in that case.
    if album in {f"{title} (radio edit)", f"{title} - radio edit"}:
        title = album
    best = None
    best_rank = None
    for item in items:
        credit = next(
            (a for a in item["artists"] if _normalize(a["name"]) == artist), None
        )
        if credit is None:
            continue
        name = _normalize(item["name"])
        release = _normalize(item.get("album", {}).get("name", ""))
        same_album = bool(album) and _without_feature(release) == album
        if (
            name != title
            and _without_feature(name) != title
            and name != _without_feature(title)
        ):
            continue
        rank = (same_album, name == title)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = item, credit
    return best


class SpotifyClient:
    token_url = "https://accounts.spotify.com/api/token"
    base_url = "https://api.spotify.com/v1"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        user_agent: str,
        timeout_secs: float = 30.0,
        max_retry_after_secs: int = 120,
        artist_cache_size: int = 5000,
        http: Optional[HttpClient] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret

        self._token: Optional[str] = None
        self._token_expiry_unix: float = 0.0

        self._artist_cache: "OrderedDict[str, str]" = OrderedDict()
        self._artist_cache_size = int(artist_cache_size)

        self._token_session = requests.Session()
        self._token_session.headers["User-Agent"] = user_agent

        if http is not None:
            self.http = http
        else:
            self.http = HttpClient(
                user_agent=user_agent,
                timeout_secs=timeout_secs,
                retry=RetryConfig(max_retry_after_secs=int(max_retry_after_secs)),
            )

    def search_track_first(
        self, *, track_name: str, artist_name: str
    ) -> Optional[Dict[str, Any]]:
        """Return the first search result in Spotify order without matching it."""
        items = self._search_tracks(track_name, artist_name, limit=1)
        return items[0] if items else None

    def _search_tracks(
        self, track_name: str, artist_name: str, *, limit: int
    ) -> list[dict[str, Any]]:
        token = self._ensure_token()

        q = f'track:"{track_name}" artist:"{self._clean_artist_name(artist_name)}"'
        params = {"q": q, "type": "track", "limit": limit}

        headers = {"Authorization": f"Bearer {token}"}
        payload = self.http.get_response(
            f"{self.base_url}/search",
            params=params,
            headers=headers,
            response_error=_spotify_api_error,
            stop_on_long_retry_after=True,
        ).payload

        tracks = payload.get("tracks") if isinstance(payload, dict) else None
        items = tracks.get("items") if isinstance(tracks, dict) else None
        if not isinstance(items, list) or any(
            not isinstance(item, dict) for item in items
        ):
            raise HttpRequestError(
                "GET",
                f"{self.base_url}/search",
                message="Malformed Spotify search results",
            )
        return items

    def build_track_enrichment(
        self,
        *,
        track_name: str,
        artist_name: str,
        album_name: str | None = None,
    ) -> Optional[SpotifyTrackEnrichment]:
        """Match credited artist and title, preferring the supplied release.

        Search once and retain Spotify order among equally good candidates.
        An unmatched recording returns None.
        """
        items = self._search_tracks(track_name, artist_name, limit=5)
        for item in items:
            artists = item.get("artists")
            album = item.get("album", {})
            if (
                not isinstance(item.get("id"), str)
                or not item["id"].strip()
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
                or not isinstance(artists, list)
                or not artists
                or any(
                    not isinstance(a, dict)
                    or not isinstance(a.get("name"), str)
                    or not a["name"].strip()
                    for a in artists
                )
                or not isinstance(album, dict)
                or not isinstance(album.get("name", ""), str)
            ):
                raise HttpRequestError(
                    "GET", f"{self.base_url}/search", message="Malformed Spotify track"
                )
        selected = _select_track(
            items,
            _normalize(self._clean_artist_name(artist_name)),
            _normalize(track_name),
            _normalize(album_name or ""),
        )
        if selected is None:
            return None
        item, credit = selected
        track_id = item["id"]
        artist_id = credit.get("id")

        album_id = None
        album = item.get("album")
        if isinstance(album, dict):
            album_id = album.get("id") or None

        track_url = None
        external_urls = item.get("external_urls")
        if isinstance(external_urls, dict):
            track_url = external_urls.get("spotify") or None

        popularity = item.get("popularity")
        if popularity is not None:
            try:
                popularity = int(popularity)
            except (TypeError, ValueError):
                popularity = None

        return SpotifyTrackEnrichment(
            spotify_track_id=str(track_id),
            spotify_artist_id=str(artist_id) if artist_id else None,
            spotify_album_id=str(album_id) if album_id else None,
            spotify_track_url=str(track_url) if track_url else None,
            popularity=popularity,
            raw=item,
        )

    def _ensure_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expiry_unix:
            return self._token

        token, expires_in = self._fetch_token()
        # Refresh a bit early to avoid edge-of-expiry failures.
        self._token = token
        self._token_expiry_unix = now + max(0, int(expires_in) - 30)
        return self._token

    def _fetch_token(self) -> Tuple[str, int]:
        auth_b64 = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode("utf-8")
        ).decode("utf-8")
        headers = {
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"grant_type": "client_credentials"}

        resp = self._token_session.post(
            self.token_url, headers=headers, data=data, timeout=30
        )
        resp.raise_for_status()
        payload = resp.json()

        token = payload.get("access_token")
        expires_in = payload.get("expires_in")

        if not token or not expires_in:
            raise RuntimeError(
                "Spotify token response missing access_token or expires_in"
            )

        return str(token), int(expires_in)

    @staticmethod
    def _clean_artist_name(artist_name: str) -> str:
        patterns = [
            r"\sfeat\.",
            r"\sFeat\.",
            r"\sft\.",
            r"\sFt\.",
            r"\s\[",
            r"\sX\s",
        ]
        for pat in patterns:
            m = re.search(pat, artist_name)
            if m:
                return artist_name[: m.start()].strip()
        return artist_name.strip()
