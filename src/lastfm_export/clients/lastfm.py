import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Literal, Optional, TypeVar

from lastfm_export.clients.http import HttpClient, JsonResponse, validate_base_url
from lastfm_export.errors import (
    ConfigError,
    HttpRequestError,
    LastFMProRequiredError,
    LastFMRecentTracksAccessError,
)
from lastfm_export.integrity import (
    Ranked,
    RankingIntegrity,
    RankingPolicy,
    WindowReport,
    WindowResult,
)
from lastfm_export.models import (
    AlbumInput,
    ArtistInput,
    MetadataResponse,
    TrackInput,
    ArtistMetadataResponse,
    LastFMUser,
    LovedTrack,
    UserProfile,
    Scrobble,
    UserTopAlbum,
    UserTopArtist,
    UserTopTrack,
)
from lastfm_export.ranking_recovery import recover_ranking

Ranking = Literal["top_artists", "top_albums", "top_tracks"]
TOP_PERIODS = ("overall", "7day", "1month", "3month", "6month", "12month")


def _validate_top_period(period: str) -> None:
    if not isinstance(period, str) or period not in TOP_PERIODS:
        raise ValueError(
            f"Unsupported ranking period. Choose from {', '.join(TOP_PERIODS)}"
        )


logger = logging.getLogger(__name__)
_UserRecord = TypeVar("_UserRecord")


class LastFMClient:
    """
    Last.fm API client for scrobbles and public music metadata.

    Notes:
    - `iter_recent_tracks()` yields scrobbles newest -> oldest, matching API order.
    - "Now playing" items are skipped.
    """

    def __init__(
        self,
        *,
        api_key: str,
        username: str | None = None,
        user_agent: str,
        base_url: str = "https://ws.audioscrobbler.com/2.0/",
        http: Optional[HttpClient] = None,
    ) -> None:
        self.api_key = api_key
        self.username = username
        self.base_url = base_url
        self.http = http or HttpClient(user_agent=user_agent)

    def _require_username(self) -> str:
        if not self.username or not self.username.strip():
            raise ConfigError("A Last.fm username is required for user operations")
        return self.username

    def get_artist_top_tags(
        self,
        *,
        artist_name: str,
        mbid: str | None = None,
        autocorrect: bool = False,
    ) -> ArtistMetadataResponse:
        return self._get_artist_metadata(
            "artist.getTopTags",
            ArtistInput(artist_name, mbid),
            autocorrect=autocorrect,
        )

    def get_artist_info(
        self,
        *,
        artist_name: str,
        mbid: str | None = None,
        autocorrect: bool = False,
        lang: str = "en",
    ) -> ArtistMetadataResponse:
        return self._get_artist_metadata(
            "artist.getInfo",
            ArtistInput(artist_name, mbid),
            autocorrect=autocorrect,
            lang=lang,
        )

    def get_similar_artists(
        self,
        *,
        artist_name: str,
        mbid: str | None = None,
        limit: int = 25,
        autocorrect: bool = False,
    ) -> ArtistMetadataResponse:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        return self._get_artist_metadata(
            "artist.getSimilar",
            ArtistInput(artist_name, mbid),
            autocorrect=autocorrect,
            limit=limit,
        )

    def get_track_info(
        self,
        *,
        artist_name: str,
        track_name: str,
        track_mbid: str | None = None,
        autocorrect: bool = False,
    ) -> MetadataResponse:
        """Fetch public track info including toptags when available.

        A supplied track MBID replaces both names in the request. Last.fm may
        return another identifier or album. The raw payload is preserved.
        """
        return self._get_music_metadata(
            "track.getInfo",
            TrackInput(artist_name, track_name, track_mbid),
            autocorrect=autocorrect,
        )

    def get_similar_tracks(
        self,
        *,
        artist_name: str,
        track_name: str,
        track_mbid: str | None = None,
        limit: int = 25,
        autocorrect: bool = False,
    ) -> MetadataResponse:
        """Return up to limit similar tracks in source order, including match scores."""
        return self._get_music_metadata(
            "track.getSimilar",
            TrackInput(artist_name, track_name, track_mbid),
            autocorrect=autocorrect,
            limit=limit,
        )

    def get_album_info(
        self,
        *,
        artist_name: str,
        album_name: str,
        album_mbid: str | None = None,
        autocorrect: bool = False,
    ) -> MetadataResponse:
        """Fetch album info, including tags and tracklist when available.

        A supplied album MBID replaces both names. No fallback lookup is made.
        """
        return self._get_music_metadata(
            "album.getInfo",
            AlbumInput(artist_name, album_name, album_mbid),
            autocorrect=autocorrect,
        )

    def _get_music_metadata(
        self,
        method: str,
        item: TrackInput | AlbumInput,
        *,
        autocorrect: bool,
        limit: int | None = None,
    ) -> MetadataResponse:
        params = music_metadata_params(
            method, item, autocorrect=autocorrect, limit=limit
        )
        response = self._metadata_request(params)
        try:
            status = _music_metadata_status(method, response.payload)
        except ValueError:
            raise HttpRequestError(
                "GET",
                self.base_url,
                response.status_code,
                f"Malformed {method} response",
                payload=response.payload,
                attempts=response.attempts,
            ) from None
        return MetadataResponse(
            status, response.payload, response.status_code, response.attempts
        )

    def _metadata_request(self, params: dict[str, Any]) -> JsonResponse:
        validate_base_url(self.base_url)
        if not self.api_key or not self.api_key.strip():
            raise ConfigError("A Last.fm API key is required")
        return self.http.get_response(
            self.base_url,
            params={**params, "api_key": self.api_key},
            response_error=_lastfm_api_error,
            secrets=(self.api_key,),
        )

    def _get_artist_metadata(
        self,
        method: str,
        artist: ArtistInput,
        *,
        autocorrect: bool,
        limit: int | None = None,
        lang: str | None = None,
    ) -> ArtistMetadataResponse:
        if not isinstance(autocorrect, bool):
            raise ValueError("autocorrect must be boolean")
        params = artist_metadata_params(
            method, artist, autocorrect=autocorrect, limit=limit, lang=lang
        )
        response = self._metadata_request(params)
        payload = response.payload
        if method == "artist.getInfo":
            artist_info = payload.get("artist") if isinstance(payload, dict) else None
            if not isinstance(artist_info, dict) or not isinstance(
                artist_info.get("name"), str
            ):
                raise HttpRequestError(
                    "GET",
                    self.base_url,
                    response.status_code,
                    "Malformed artist info response",
                    payload=payload,
                    attempts=response.attempts,
                )
            bio = artist_info.get("bio") or {}
            if not isinstance(bio, dict) or any(
                bio.get(field) is not None and not isinstance(bio[field], str)
                for field in ("summary", "content")
            ):
                raise HttpRequestError(
                    "GET",
                    self.base_url,
                    response.status_code,
                    "Malformed artist biography",
                    payload=payload,
                    attempts=response.attempts,
                )
            has_text = any(
                (bio.get(field) or "").strip() for field in ("summary", "content")
            )
            return ArtistMetadataResponse(
                "success" if has_text else "empty",
                payload,
                response.status_code,
                response.attempts,
            )
        container, field = (
            ("toptags", "tag")
            if method == "artist.getTopTags"
            else ("similarartists", "artist")
        )
        block = payload.get(container) if isinstance(payload, dict) else None
        items = block.get(field) if isinstance(block, dict) else None
        if (
            isinstance(items, dict)
            and isinstance(items.get("name"), str)
            and items["name"]
        ):
            items = [items]
        if not isinstance(items, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not item["name"]
            for item in items
        ):
            raise HttpRequestError(
                "GET",
                self.base_url,
                response.status_code,
                "Malformed artist response",
                payload=payload,
                attempts=response.attempts,
            )
        return ArtistMetadataResponse(
            "success" if items else "empty",
            payload,
            response.status_code,
            response.attempts,
        )

    def iter_user_friends(
        self, *, page_size: int = 50, limit: int | None = None
    ) -> Iterator[LastFMUser]:
        """Yield the connections returned by user.getFriends in API order."""
        yielded = False
        try:
            for user in self._iter_user_records(
                method="user.getFriends",
                container="friends",
                field="user",
                page_size=page_size,
                limit=limit,
                parse=_parse_user,
                extra_params={"recenttracks": 0},
            ):
                yielded = True
                yield user
        except HttpRequestError as error:
            if (
                yielded
                or error.provider_code != 6
                or error.status_code not in {200, 400}
                or not isinstance(error.payload, dict)
                or error.payload.get("message") != "no such page"
            ):
                raise
            # Last.fm reports an empty first page this way, but the user may
            # also have disappeared. Confirm identity before returning no users.
            name = self.get_user_info()["user"].get("name")
            if (
                not isinstance(name, str)
                or name.casefold() != self._require_username().casefold()
            ):
                raise

    def iter_user_top_artists(
        self,
        *,
        period: str = "overall",
        page_size: int = 50,
        limit: int | None = None,
        integrity_policy: RankingPolicy = "strict",
        on_warning: Callable[[str], None] | None = None,
    ) -> Iterator[UserTopArtist]:
        """Yield up to limit ranked artists. Exhaust the iterator before saving.

        Strict mode raises HttpRequestError on inconsistent ranks, increasing
        playcounts or matching entries across pages. "warn" retains those rows.
        Ambiguous repeats always warn. The final summary goes to on_warning
        or warnings.warn. Checks cover only the requested rows.
        """
        _validate_top_period(period)
        integrity = RankingIntegrity(integrity_policy)
        yield from self._iter_user_records(
            **_RANKINGS["top_artists"],
            check_page=integrity.check_page,
            page_size=page_size,
            limit=limit,
            extra_params={"period": period},
        )
        integrity.report(on_warning)

    def iter_user_top_tracks(
        self,
        *,
        period: str = "overall",
        page_size: int = 50,
        limit: int | None = None,
        integrity_policy: RankingPolicy = "strict",
        on_warning: Callable[[str], None] | None = None,
    ) -> Iterator[UserTopTrack]:
        """Yield up to limit ranked tracks. Exhaust the iterator before saving.

        Strict mode raises HttpRequestError on inconsistent ranks, increasing
        playcounts or matching entries across pages. "warn" retains those rows.
        Ambiguous repeats always warn. The final summary goes to on_warning
        or warnings.warn. Checks cover only the requested rows.
        """
        _validate_top_period(period)
        integrity = RankingIntegrity(integrity_policy)
        yield from self._iter_user_records(
            **_RANKINGS["top_tracks"],
            check_page=integrity.check_page,
            page_size=page_size,
            limit=limit,
            extra_params={"period": period},
        )
        integrity.report(on_warning)

    def iter_user_top_albums(
        self,
        *,
        period: str = "overall",
        page_size: int = 50,
        limit: int | None = None,
        integrity_policy: RankingPolicy = "strict",
        on_warning: Callable[[str], None] | None = None,
    ) -> Iterator[UserTopAlbum]:
        """Yield up to limit ranked albums. Exhaust the iterator before saving.

        Strict mode raises HttpRequestError on inconsistent ranks, increasing
        playcounts or matching entries across pages. "warn" retains those rows.
        Ambiguous repeats always warn. The final summary goes to on_warning
        or warnings.warn. Checks cover only the requested rows.
        """
        _validate_top_period(period)
        integrity = RankingIntegrity(integrity_policy)
        yield from self._iter_user_records(
            **_RANKINGS["top_albums"],
            check_page=integrity.check_page,
            page_size=page_size,
            limit=limit,
            extra_params={"period": period},
        )
        integrity.report(on_warning)

    def collect_user_ranking(
        self,
        kind: Ranking,
        *,
        period: str = "overall",
        page_size: int = 50,
        limit: int | None = None,
        integrity_policy: RankingPolicy = "strict",
        on_warning: Callable[[str], None] | None = None,
    ) -> list[Ranked]:
        """Buffer top_artists, top_tracks or top_albums in Last.fm order.

        A complete ranking with a repeated tie across pages may be repaired
        using up to two extra requests. Partial rankings and streaming iterators
        never attempt repair. Unresolved violations raise HttpRequestError in
        strict mode. With "warn", unresolved rankings retain the original rows.
        Transport and malformed response errors remain fatal in both modes.
        Repairs and warnings go to on_warning or warnings.warn. Even a ranking
        that passes all checks may be incomplete.
        """
        _validate_top_period(period)
        if kind not in _RANKINGS:
            raise ValueError("Expected top_artists, top_tracks or top_albums")
        endpoint = _RANKINGS[kind]
        integrity = RankingIntegrity(integrity_policy, recover=True)
        rows = list(
            self._iter_user_records(
                **endpoint,
                page_size=page_size,
                limit=limit,
                check_page=integrity.check_page,
                extra_params={"period": period},
            )
        )

        def fetch(page: int, size: int) -> list[Ranked]:
            _, _, records = self._fetch_user_page(
                **endpoint,
                extra_params={"period": period},
                page=page,
                size=size,
                recovery_total=len(rows),
            )
            return records

        replacement = recover_ranking(rows, page_size, integrity, fetch)
        if replacement is not None:
            rows, integrity = replacement
        if integrity.repeat_error and integrity_policy == "strict":
            detail = integrity.repeat_error
            if integrity.recovery:
                detail += " Could not verify replacement rows."
            raise HttpRequestError(
                "GET",
                self.base_url,
                message=f"Invalid {endpoint['method']} response: {detail}",
            )
        integrity.report(on_warning)
        return rows

    def _fetch_user_page(
        self,
        *,
        method: str,
        container: str,
        field: str,
        parse: Callable[[dict[str, Any]], _UserRecord],
        extra_params: dict[str, Any],
        page: int,
        size: int,
        recovery_total: int | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[_UserRecord]]:
        """Parse a primary or recovery page, keeping raw items for page checks."""
        username = self._require_username()
        payload = self._get_user_payload(
            dict(
                method=method,
                user=username,
                api_key=self.api_key,
                format="json",
                page=page,
                limit=size,
                **extra_params,
            ),
            container=container,
            retry=recovery_total is None,
        )
        block = payload[container]
        try:
            attrs = block["@attr"]
            if not isinstance(attrs, dict):
                raise ValueError("Invalid pagination metadata")
            if "user" in attrs and (
                not isinstance(attrs["user"], str)
                or attrs["user"].casefold() != username.casefold()
            ):
                raise ValueError("Response belongs to another user")
            items = block[field]
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                raise ValueError("Invalid record list")
            records = [parse(item) for item in items]
            if recovery_total is not None:
                if not records:
                    raise ValueError("Missing recovery records")
                if (
                    _user_count(attrs["page"]) != page
                    or _user_count(attrs["perPage"]) != size
                    or _user_count(attrs["total"]) != recovery_total
                    or _user_count(attrs["totalPages"])
                    != (recovery_total + size - 1) // size
                ):
                    # The new page cannot be aligned with the original snapshot.
                    return attrs, items, []
            return attrs, items, records
        except (KeyError, TypeError, ValueError) as exc:
            raise HttpRequestError(
                "GET",
                self.base_url,
                message=f"Invalid {method} response: {exc}",
            ) from None

    def iter_user_loved_tracks(
        self, *, page_size: int = 50, limit: int | None = None
    ) -> Iterator[LovedTrack]:
        """Yield current loved tracks in API order, up to limit records."""
        yield from self._iter_user_records(
            method="user.getLovedTracks",
            container="lovedtracks",
            field="track",
            page_size=page_size,
            limit=limit,
            parse=_parse_loved_track,
            extra_params={},
        )

    def get_user_profile(self) -> UserProfile:
        """Return the account and library statistics reported by Last.fm."""
        user = self.get_user_info()["user"]
        try:
            name = _required_name(user)
            if name.casefold() != self._require_username().casefold():
                raise ValueError("Response belongs to another user")
            registered = user.get("registered")
            if isinstance(registered, dict):
                registered = registered.get("unixtime")
            return UserProfile(
                username=name,
                registered_at_unix=_optional_count(registered),
                playcount=_user_count(user["playcount"]),
                artist_count=_optional_count(user.get("artist_count")),
                album_count=_optional_count(user.get("album_count")),
                track_count=_optional_count(user.get("track_count")),
                country=_optional_text(user.get("country")),
                url=_optional_text(user.get("url")),
                raw=user,
            )
        except (KeyError, ValueError) as exc:
            raise HttpRequestError(
                "GET", self.base_url, message=f"Invalid user.getInfo response: {exc}"
            ) from None

    def _iter_user_records(
        self,
        *,
        method: str,
        container: str,
        field: str,
        page_size: int,
        limit: int | None,
        parse: Callable[[dict[str, Any]], _UserRecord],
        extra_params: dict[str, Any],
        check_page: Callable[[Sequence[_UserRecord], int, int, bool], None]
        | None = None,
    ) -> Iterator[_UserRecord]:
        if type(page_size) is not int or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit must be a positive integer or None")
        request_size = min(page_size, limit) if limit is not None else page_size
        page = 1
        yielded = 0
        expected_totals = None
        seen_pages: set[str] = set()
        while True:
            attrs, items, records = self._fetch_user_page(
                method=method,
                container=container,
                field=field,
                parse=parse,
                page=page,
                size=request_size,
                extra_params=extra_params,
            )
            try:
                pages = _user_count(attrs["totalPages"])
                total = _user_count(attrs["total"])
                if (total > 0 and pages == 0) or (total == 0 and pages > 1):
                    raise ValueError("Inconsistent pagination totals")
                if (
                    "page" in attrs
                    and _user_count(attrs["page"], positive=True) != page
                ):
                    raise ValueError("Unexpected page number")
                totals = (pages, total)
                if expected_totals is not None and totals != expected_totals:
                    raise ValueError("Pagination totals changed")
                expected_totals = totals
                if not records and (total != 0 or page < pages):
                    raise ValueError("Empty page before the reported end")
                if records and (total == 0 or yielded + len(records) > total):
                    raise ValueError("Records exceed the reported total")
                signature = hashlib.sha256(
                    json.dumps(items, sort_keys=True, ensure_ascii=False).encode(
                        "utf-8"
                    )
                ).hexdigest()
                if records and signature in seen_pages:
                    raise ValueError("Repeated page")
                if page >= pages and yielded + len(records) != total:
                    raise ValueError("Record count differs from the reported total")
                if check_page is not None:
                    requested = records if limit is None else records[: limit - yielded]
                    aligned = (
                        (limit is None or limit >= total)
                        and yielded == (page - 1) * request_size
                        and len(records) == min(request_size, total - yielded)
                        and str(attrs.get("perPage", request_size)) == str(request_size)
                        and pages == (total + request_size - 1) // request_size
                    )
                    check_page(requested, page, yielded, aligned)
            except (KeyError, TypeError, ValueError) as exc:
                raise HttpRequestError(
                    "GET", self.base_url, message=f"Invalid {method} response: {exc}"
                ) from None
            seen_pages.add(signature)
            for record in records:
                yield record
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            if page >= pages:
                return
            page += 1

    def get_user_info(self) -> Dict[str, Any]:
        params = {
            "method": "user.getinfo",
            "user": self._require_username(),
            "api_key": self.api_key,
            "format": "json",
        }
        return self._get_user_payload(params, container="user")

    def _get_user_payload(
        self, params: Dict[str, Any], *, container: str, retry: bool = True
    ) -> Dict[str, Any]:
        validate_base_url(self.base_url)
        if not self.api_key or not self.api_key.strip():
            raise ConfigError("A Last.fm API key is required")
        response = self.http.get_response(
            self.base_url,
            params=params,
            response_error=_lastfm_api_error,
            secrets=(self.api_key,),
            **({} if retry else {"retry": False}),
        )
        payload = response.payload
        if not isinstance(payload, dict) or not isinstance(
            payload.get(container), dict
        ):
            raise HttpRequestError(
                "GET",
                self.base_url,
                response.status_code,
                f"Malformed Last.fm {container} response",
                attempts=response.attempts,
            )
        return payload

    def get_user_registration_unix(self) -> Optional[int]:
        """Return the account registration timestamp when Last.fm exposes it."""
        registered = self.get_user_info().get("user", {}).get("registered")
        if isinstance(registered, dict):
            registered = registered.get("unixtime")
        try:
            return int(registered)
        except (TypeError, ValueError):
            return None

    def get_user_history_start_unix(self, *, min_unix: int = 0) -> int:
        """Choose a full-history lower bound without assuming registration is earliest.

        If older scrobbles exist, search for their earliest UTC month using
        prefix counts instead of walking empty months. Set min_unix to exclude
        timestamps before a known lower bound. The default includes epoch records.
        """
        if type(min_unix) is not int or min_unix < 0:
            raise ValueError("min_unix must be a nonnegative integer")
        registered = self.get_user_registration_unix()
        if registered is None or registered <= 0:
            raise ConfigError("Could not determine the Last.fm registration timestamp")
        if min_unix >= registered:
            return min_unix
        latest = self._history_probe_latest(registered - 1, from_unix=min_unix)
        if latest is None:
            return registered
        date = datetime.fromtimestamp(latest, timezone.utc)
        floor = datetime.fromtimestamp(min_unix, timezone.utc)
        lower = (floor.year - 1970) * 12 + floor.month - 1
        upper = (date.year - 1970) * 12 + date.month - 1
        while lower < upper:
            middle = (lower + upper) // 2
            next_month = datetime(
                1970 + (middle + 1) // 12,
                (middle + 1) % 12 + 1,
                1,
                tzinfo=timezone.utc,
            )
            if (
                self._history_probe_latest(
                    int(next_month.timestamp()) - 1, from_unix=min_unix
                )
                is None
            ):
                lower = middle + 1
            else:
                upper = middle
        return max(
            min_unix,
            int(
                datetime(
                    1970 + lower // 12,
                    lower % 12 + 1,
                    1,
                    tzinfo=timezone.utc,
                ).timestamp()
            ),
        )

    def find_oldest_scrobble_unix(self, *, from_unix: int, to_unix: int) -> int | None:
        """Find an inclusive start for a bounded export, or None for an empty range."""
        if not 0 <= from_unix <= to_unix:
            raise ValueError("Invalid history search bounds")
        first = self._get_recent_tracks_page(
            page=1, from_unix=from_unix, to_unix=to_unix, limit=200
        )["recenttracks"]
        pages = self._extract_total_pages(first)
        total = self._extract_total(first)
        if total and pages and pages == (total + 199) // 200:
            try:
                last = (
                    first
                    if pages == 1
                    else self._get_recent_tracks_page(
                        page=pages, from_unix=from_unix, to_unix=to_unix, limit=200
                    )["recenttracks"]
                )
            except HttpRequestError as exc:
                if exc.fatal or exc.status_code not in {400, 404}:
                    raise
            else:
                tracks = last["track"]
                if isinstance(tracks, dict):
                    tracks = [tracks]
                records = [self._parse_scrobble(track) for track in tracks]
                timestamps = [
                    record.timestamp_unix for record in records if record is not None
                ]
                if (
                    self._extract_total(last) == total
                    and self._extract_total_pages(last) == pages
                    and str(last.get("@attr", {}).get("page")) == str(pages)
                    and len(timestamps) == total - (pages - 1) * 200
                    and all(
                        from_unix <= timestamp <= to_unix for timestamp in timestamps
                    )
                ):
                    oldest = min(timestamps)
                    # A shifted last page could still look valid. Confirm the skipped prefix.
                    if (
                        oldest == from_unix
                        or self._history_probe_latest(oldest - 1, from_unix=from_unix)
                        is None
                    ):
                        return oldest
        elif total == 0 and first["track"] == []:
            return None

        latest = self._history_probe_latest(to_unix, from_unix=from_unix)
        if latest is None:
            return None
        # Prefix queries work even when the provider cannot serve the last page.
        lower, upper = from_unix, latest
        while upper - lower >= 86_400:
            middle = (lower + upper) // 2
            if self._history_probe_latest(middle, from_unix=from_unix) is None:
                lower = middle + 1
            else:
                upper = middle
        return lower

    def _history_probe_latest(self, to_unix: int, *, from_unix: int) -> int | None:
        payload = self._get_recent_tracks_page(
            page=1, from_unix=from_unix, to_unix=to_unix, limit=1
        )
        total = self._extract_total(payload["recenttracks"])
        if total is None or total < 0:
            raise HttpRequestError(
                "GET",
                self.base_url,
                message="Missing or invalid total in pre-registration history probe",
            )
        tracks = payload["recenttracks"]["track"]
        if isinstance(tracks, dict):
            tracks = [tracks]
        records = [self._parse_scrobble(item) for item in tracks]
        dated = [record.timestamp_unix for record in records if record is not None]
        if bool(total) != bool(dated) or any(
            not from_unix <= timestamp <= to_unix for timestamp in dated
        ):
            raise HttpRequestError(
                "GET",
                self.base_url,
                message="Inconsistent pre-registration history probe",
            )
        return max(dated) if dated else None

    def fetch_recent_tracks_window(
        self, *, from_unix: int, to_unix: int, page_size: int = 200
    ) -> WindowResult:
        """Fetch one bounded window while collecting integrity evidence."""
        if type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError("page_size must be an integer between 1 and 200")
        if from_unix > to_unix:
            raise ValueError("from_unix must not exceed to_unix")

        report = WindowReport(from_unix=from_unix, to_unix=to_unix)
        scrobbles: list[Scrobble] = []
        page = 1
        previous_raw: list[dict[str, Any]] | None = None
        previous_ts: int | None = None
        seen_pages: set[bytes] = set()
        expected_pages = None
        expected_size = None

        while True:
            payload = self._get_recent_tracks_page(
                page=page, from_unix=from_unix, to_unix=to_unix, limit=page_size
            )
            recent = payload.get("recenttracks", {})
            raw_tracks = recent.get("track", [])
            if isinstance(raw_tracks, dict):
                raw_tracks = [raw_tracks]
            if not isinstance(raw_tracks, list):
                raw_tracks = []

            attrs = recent.get("@attr", {})
            report.page_count += 1
            try:
                total = _user_count(attrs.get("total"))
                if (
                    "page" in attrs
                    and _user_count(attrs["page"], positive=True) != page
                ):
                    raise ValueError("unexpected page number")
                if "perPage" in attrs:
                    size = _user_count(attrs["perPage"], positive=True)
                    if size > page_size or expected_size not in (None, size):
                        raise ValueError("inconsistent perPage")
                    expected_size = size
                if "totalPages" in attrs:
                    pages = _user_count(attrs["totalPages"])
                    if expected_pages not in (None, pages):
                        raise ValueError("totalPages changed")
                    if (total and pages < page) or (not total and pages > 1):
                        raise ValueError("inconsistent totalPages")
                    expected_pages = pages
                if page == 1:
                    report.api_total = total
                elif total != report.api_total:
                    raise ValueError("API total changed between pages")
            except ValueError as exc:
                report.violations.append(f"invalid pagination on page {page}: {exc}")
                break

            if not raw_tracks:
                if total or (expected_pages is not None and page < expected_pages):
                    report.violations.append(f"empty page {page} before reported end")
                break

            current_raw = [
                item
                for item in raw_tracks
                if not (
                    isinstance(item.get("@attr"), dict)
                    and item["@attr"].get("nowplaying") == "true"
                )
            ]
            if current_raw:
                signature = hashlib.sha256(
                    json.dumps(current_raw, sort_keys=True).encode()
                ).digest()
                if signature in seen_pages or (
                    previous_raw and _page_overlap(previous_raw, current_raw)
                ):
                    report.violations.append(
                        f"exact raw-payload overlap at page {page}"
                    )
                seen_pages.add(signature)

            for item in current_raw:
                scrobble = self._parse_scrobble(item)
                if scrobble is None:
                    continue
                if not from_unix <= scrobble.timestamp_unix <= to_unix:
                    report.violations.append("record outside requested UTC window")
                if previous_ts is not None and scrobble.timestamp_unix > previous_ts:
                    report.violations.append("timestamp order reversal")
                previous_ts = scrobble.timestamp_unix
                scrobbles.append(scrobble)

            previous_raw = current_raw
            if expected_pages is not None and page >= expected_pages:
                break
            if expected_pages is None and (len(scrobbles) >= total or not current_raw):
                break
            if page >= max(total, 1):
                report.violations.append("pagination exceeds reported total")
                break
            page += 1

        report.materialized_count = len(scrobbles)
        if report.api_total is None:
            report.violations.append("API response omitted total")
        elif report.api_total != report.materialized_count:
            report.violations.append(
                f"API total {report.api_total} differs from materialized count {report.materialized_count}"
            )
        return WindowResult(scrobbles=scrobbles, report=report)

    def iter_recent_tracks(
        self,
        *,
        from_unix: Optional[int] = None,
        to_unix: Optional[int] = None,
        page_size: int = 200,
        page_limit: Optional[int] = None,
        on_page: Optional[Callable[[int], None]] = None,
    ) -> Iterator[Scrobble]:
        """
        Yield scrobbles newest -> oldest.

        Args:
            from_unix: Inclusive start timestamp (seconds).
            to_unix: Inclusive end timestamp (seconds).
            page_size: Last.fm limit per page (commonly up to 200).
            page_limit: If set, stops after yielding pages up to this count.
        """
        if page_size <= 0:
            raise ValueError("page_size must be > 0")
        if from_unix is not None and to_unix is not None and from_unix > to_unix:
            raise ValueError("from_unix must not exceed to_unix")

        page = 1
        pages_seen = 0

        while True:
            payload = self._get_recent_tracks_page(
                page=page,
                from_unix=from_unix,
                to_unix=to_unix,
                limit=page_size,
            )

            recent = payload.get("recenttracks", {})
            tracks = recent.get("track", [])

            # Last.fm sometimes returns a dict for a single track, normalize to list.
            if isinstance(tracks, dict):
                tracks = [tracks]

            if not tracks:
                return

            yielded_any = False
            for item in tracks:
                scrobble = self._parse_scrobble(item)
                if scrobble is None:
                    continue
                yielded_any = True
                yield scrobble

            # If the page contained only "now playing" items, move on.
            if not yielded_any:
                pass

            pages_seen += 1
            if on_page is not None:
                on_page(pages_seen)
            if page_limit is not None and pages_seen >= page_limit:
                return

            total_pages = self._extract_total_pages(recent)
            if total_pages is not None and page >= total_pages:
                return

            page += 1

    def _get_recent_tracks_page(
        self,
        *,
        page: int,
        from_unix: Optional[int],
        to_unix: Optional[int],
        limit: int,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "method": "user.getrecenttracks",
            "user": self._require_username(),
            "api_key": self.api_key,
            "format": "json",
            "limit": limit,
            "page": page,
        }
        if from_unix is not None:
            params["from"] = int(from_unix)
        if to_unix is not None:
            # The API excludes `to`; the public Python interface includes it.
            params["to"] = int(to_unix) + 1

        try:
            payload = self._get_user_payload(params, container="recenttracks")
            recent = payload["recenttracks"]
            tracks = recent.get("track")
            if not isinstance(tracks, (list, dict)) or (
                isinstance(tracks, list)
                and any(not isinstance(item, dict) for item in tracks)
            ):
                raise HttpRequestError(
                    "GET", self.base_url, message="Malformed Last.fm track list"
                )
            attributes = recent.get("@attr", {})
            if not isinstance(attributes, dict):
                raise HttpRequestError(
                    "GET",
                    self.base_url,
                    message="Malformed Last.fm pagination metadata",
                )
            returned_user = attributes.get("user")
            if returned_user is not None and (
                not isinstance(returned_user, str)
                or returned_user.casefold() != self._require_username().casefold()
            ):
                raise HttpRequestError(
                    "GET", self.base_url, message="Last.fm returned a different user"
                )
            return payload
        except HttpRequestError as e:
            if e.provider_code == 17 or (
                isinstance(e.payload, dict) and str(e.payload.get("error")) == "17"
            ):
                raise LastFMRecentTracksAccessError(
                    "Last.fm denied access to this account's recent listening history. "
                    "Check that 'Hide recent listening information' is disabled "
                    "in your Last.fm privacy settings."
                ) from e

            # Add contextual info for debugging without changing exception shape.
            logger.error("Last.fm request failed: %s", e)
            raise

    @staticmethod
    def _extract_total_pages(recenttracks: Dict[str, Any]) -> Optional[int]:
        attr = recenttracks.get("@attr")
        if not isinstance(attr, dict):
            return None
        total = attr.get("totalPages")
        if total is None:
            return None
        try:
            return int(total)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _extract_total(recenttracks: Dict[str, Any]) -> Optional[int]:
        attr = recenttracks.get("@attr")
        if not isinstance(attr, dict):
            return None
        total = attr.get("total")
        try:
            return int(total)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_scrobble(item: Dict[str, Any]) -> Optional[Scrobble]:
        # Skip "now playing" (has no stable timestamp).
        attr = item.get("@attr")
        if isinstance(attr, dict) and attr.get("nowplaying") == "true":
            return None

        date = item.get("date")
        if not isinstance(date, dict) or "uts" not in date:
            return None

        try:
            ts = int(date["uts"])
        except (TypeError, ValueError):
            return None

        artist = item.get("artist")
        artist_name = None
        if isinstance(artist, dict):
            artist_name = artist.get("#text")

        track_name = item.get("name")
        album = item.get("album")
        album_name = None
        if isinstance(album, dict):
            album_name = album.get("#text") or None

        if not artist_name or not track_name:
            return None

        mbid = item.get("mbid") or None

        return Scrobble(
            artist_name=str(artist_name),
            track_name=str(track_name),
            album_name=str(album_name) if album_name is not None else None,
            timestamp_unix=ts,
            mbid=str(mbid) if mbid is not None and str(mbid) else None,
            raw=item,
        )


def _user_count(value: Any, *, positive: bool = False) -> int:
    if type(value) is not int and not (isinstance(value, str) and value.isdecimal()):
        raise ValueError("Expected an integer count")
    count = int(value)
    if count < (1 if positive else 0):
        raise ValueError("Count is out of range")
    return count


def _required_name(item: dict[str, Any]) -> str:
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("name"), str)
        or not item["name"].strip()
    ):
        raise ValueError("Missing or invalid name")
    return item["name"]


def _optional_count(value: Any) -> int | None:
    return None if value is None else _user_count(value)


def _optional_text(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected text")
    return value or None


def _parse_loved_track(item: dict[str, Any]) -> LovedTrack:
    name = _required_name(item)
    artist = item["artist"]
    date = item.get("date")
    if date is not None and not isinstance(date, dict):
        raise ValueError("Invalid love date")
    return LovedTrack(
        artist_name=_required_name(artist),
        track_name=name,
        loved_at_unix=_optional_count(date.get("uts") if date else None),
        mbid=_optional_text(item.get("mbid")),
        artist_mbid=_optional_text(artist.get("mbid")),
        track_url=_optional_text(item.get("url")),
        artist_url=_optional_text(artist.get("url")),
        raw=item,
    )


def _parse_user(item: dict[str, Any]) -> LastFMUser:
    return LastFMUser(username=_required_name(item), raw=item)


def _top_rank(item: dict[str, Any]) -> int | None:
    attrs = item.get("@attr", {})
    if not isinstance(attrs, dict):
        raise ValueError("Invalid rank metadata")
    return _user_count(attrs["rank"], positive=True) if "rank" in attrs else None


def _parse_user_artist(item: dict[str, Any]) -> UserTopArtist:
    return UserTopArtist(
        artist_name=_required_name(item),
        playcount=_user_count(item["playcount"]),
        rank=_top_rank(item),
        mbid=_optional_text(item.get("mbid")),
        raw=item,
    )


def _parse_user_track(item: dict[str, Any]) -> UserTopTrack:
    name = _required_name(item)
    artist = item["artist"]
    return UserTopTrack(
        artist_name=_required_name(artist),
        track_name=name,
        playcount=_user_count(item["playcount"]),
        rank=_top_rank(item),
        mbid=_optional_text(item.get("mbid")),
        artist_mbid=_optional_text(artist.get("mbid")),
        raw=item,
    )


def _parse_user_album(item: dict[str, Any]) -> UserTopAlbum:
    name = _required_name(item)
    artist = item["artist"]
    return UserTopAlbum(
        artist_name=_required_name(artist),
        album_name=name,
        playcount=_user_count(item["playcount"]),
        rank=_top_rank(item),
        mbid=_optional_text(item.get("mbid")),
        artist_mbid=_optional_text(artist.get("mbid")),
        raw=item,
    )


_RANKINGS = {
    "top_artists": dict(
        method="user.getTopArtists",
        container="topartists",
        field="artist",
        parse=_parse_user_artist,
    ),
    "top_tracks": dict(
        method="user.getTopTracks",
        container="toptracks",
        field="track",
        parse=_parse_user_track,
    ),
    "top_albums": dict(
        method="user.getTopAlbums",
        container="topalbums",
        field="album",
        parse=_parse_user_album,
    ),
}


def _page_overlap(
    previous: list[dict[str, Any]], current: list[dict[str, Any]]
) -> bool:
    """Detect any exact raw suffix/prefix overlap without deduplicating it."""
    max_overlap = min(len(previous), len(current))
    left = [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in previous]
    right = [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in current]
    for size in range(1, max_overlap + 1):
        if left[-size:] == right[:size]:
            return True
    return False


def music_metadata_params(
    method: str,
    item: TrackInput | AlbumInput,
    *,
    autocorrect: bool,
    limit: int | None = None,
) -> dict[str, Any]:
    """Build the same credential-free parameters for planning and execution."""
    if not isinstance(autocorrect, bool):
        raise ValueError("autocorrect must be boolean")
    params = {"method": method, "format": "json", "autocorrect": int(autocorrect)}
    if isinstance(item, TrackInput):
        mbid = item.track_mbid
        names = {"artist": item.artist_name, "track": item.track_name}
    else:
        mbid = item.album_mbid
        names = {"artist": item.artist_name, "album": item.album_name}
    params.update({"mbid": mbid} if mbid else names)
    if method == "track.getSimilar":
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        params["limit"] = limit
    return params


def _named_items(block: Any, field: str) -> list[dict[str, Any]]:
    items = block.get(field) if isinstance(block, dict) else None
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        raise ValueError("Missing or invalid list")
    for item in items:
        _required_name(item)
    return items


def _music_metadata_status(method: str, payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("Missing payload")
    if method == "track.getSimilar":
        tracks = _named_items(payload.get("similartracks"), "track")
        for track in tracks:
            _required_name(track.get("artist"))
        return "success" if tracks else "empty"

    entity = method.split(".")[0]
    info = payload.get(entity)
    _required_name(info)
    if entity == "track":
        _required_name(info.get("artist"))
        tags = info.get("toptags")
    else:
        artist = info.get("artist")
        if not isinstance(artist, str) or not artist.strip():
            raise ValueError("Missing album artist")
        tags = info.get("tags")
        if info.get("tracks") not in (None, ""):
            _named_items(info["tracks"], "track")
    if tags not in (None, ""):
        _named_items(tags, "tag")
    return "success"


def artist_metadata_params(
    method: str,
    artist: ArtistInput,
    *,
    autocorrect: bool = False,
    limit: int | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    params = {"method": method, "format": "json", "autocorrect": int(autocorrect)}
    if lang is not None:
        if not isinstance(lang, str) or not lang.strip():
            raise ValueError("lang must be a nonempty string")
        params["lang"] = lang
    params.update(
        {"mbid": artist.mbid} if artist.mbid else {"artist": artist.artist_name}
    )
    if limit is not None:
        params["limit"] = limit
    return params


def _lastfm_api_error(response: JsonResponse) -> HttpRequestError | None:
    payload = response.payload
    if not isinstance(payload, dict) or "error" not in payload:
        return None
    try:
        code = int(payload["error"])
    except (TypeError, ValueError):
        code = None
    message = str(payload.get("message", "")).strip().casefold()
    if code == 33 and (
        message == "pro required" or message.startswith("pro required - ")
    ):
        return LastFMProRequiredError(
            "GET",
            "",
            message="This Last.fm method requires an active Pro subscription on the account that owns the API key.",
            provider_code=code,
            fatal=True,
        )
    return HttpRequestError(
        "GET",
        "",
        message="Last.fm API error",
        payload=payload,
        provider_code=code,
        retryable=code in {8, 11, 16, 29},
        fatal=code in {2, 3, 4, 5, 9, 10, 13, 26},
    )
