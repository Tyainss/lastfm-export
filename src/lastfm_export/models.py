from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class LastFMUser:
    username: str
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record: dict[str, Any] = {"username": self.username}
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class UserTopArtist:
    artist_name: str
    playcount: int
    rank: int | None = None
    mbid: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "artist_name": self.artist_name,
            "playcount": self.playcount,
            "rank": self.rank,
            "mbid": self.mbid,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class UserTopTrack:
    artist_name: str
    track_name: str
    playcount: int
    rank: int | None = None
    mbid: str | None = None
    artist_mbid: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "artist_name": self.artist_name,
            "track_name": self.track_name,
            "playcount": self.playcount,
            "rank": self.rank,
            "mbid": self.mbid,
            "artist_mbid": self.artist_mbid,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class UserTopAlbum:
    artist_name: str
    album_name: str
    playcount: int
    rank: int | None = None
    mbid: str | None = None
    artist_mbid: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "artist_name": self.artist_name,
            "album_name": self.album_name,
            "playcount": self.playcount,
            "rank": self.rank,
            "mbid": self.mbid,
            "artist_mbid": self.artist_mbid,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class Scrobble:
    """
    A single Last.fm scrobble.

    timestamp_unix:
      - Unix timestamp in seconds (int)
      - For "now playing" items, Last.fm may not provide a timestamp; those should be skipped upstream.

    raw:
      - Original per-track payload returned by Last.fm, when available.
    """

    artist_name: str
    track_name: str
    album_name: str | None
    timestamp_unix: int
    mbid: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "artist_name": self.artist_name,
            "track_name": self.track_name,
            "album_name": self.album_name,
            "timestamp_unix": self.timestamp_unix,
            "mbid": self.mbid,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class SpotifyTrackEnrichment:
    """
    Minimal Spotify metadata for a track lookup.

    `raw` contains the original per-track payload returned by Spotify, when available.
    """

    spotify_track_id: str
    spotify_artist_id: str | None
    spotify_album_id: str | None
    spotify_track_url: str | None
    popularity: int | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "spotify_track_id": self.spotify_track_id,
            "spotify_artist_id": self.spotify_artist_id,
            "spotify_album_id": self.spotify_album_id,
            "spotify_track_url": self.spotify_track_url,
            "popularity": self.popularity,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class EnrichedScrobble:
    scrobble: Scrobble
    spotify: SpotifyTrackEnrichment | None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        base = self.scrobble.to_record(include_raw=include_raw)
        if self.spotify is None:
            base["spotify"] = None
        else:
            base["spotify"] = self.spotify.to_record(include_raw=include_raw)
        return base


def _validate_name(value: str, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonblank string")


def _validate_mbid(value: str | None, field: str, entity: str) -> None:
    if value is None:
        return
    try:
        valid = isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{field} must be {entity} UUID string")


@dataclass(frozen=True, slots=True)
class ArtistInput:
    """Caller-supplied name and optional artist MBID; no identity inference."""

    artist_name: str
    mbid: str | None = None

    def __post_init__(self) -> None:
        _validate_name(self.artist_name, "artist_name")
        _validate_mbid(self.mbid, "mbid", "an artist")

    def to_record(self) -> dict[str, Any]:
        return {"artist_name": self.artist_name, "mbid": self.mbid}


@dataclass(frozen=True, slots=True)
class TrackInput:
    """A track lookup. Supply a track MBID only when its identity is known."""

    artist_name: str
    track_name: str
    track_mbid: str | None = None

    def __post_init__(self) -> None:
        _validate_name(self.artist_name, "artist_name")
        _validate_name(self.track_name, "track_name")
        _validate_mbid(self.track_mbid, "track_mbid", "a track")

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AlbumInput:
    """An album lookup. Never supply the track or artist MBID as album_mbid."""

    artist_name: str
    album_name: str
    album_mbid: str | None = None

    def __post_init__(self) -> None:
        _validate_name(self.artist_name, "artist_name")
        _validate_name(self.album_name, "album_name")
        _validate_mbid(self.album_mbid, "album_mbid", "an album")

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class MetadataResponse:
    """Provider outcome with the original payload, without asserting identity."""

    status: str
    raw_response: Any
    http_status: int
    wire_attempts: int


@dataclass(frozen=True, slots=True)
class ArtistMetadataResponse(MetadataResponse):
    """Provider outcome without an assertion about artist identity or tag quality."""


@dataclass(frozen=True, slots=True)
class ArtistMetadataResult:
    schema_version: int
    collection_id: str
    request_id: str
    attempt: int
    input_artist: dict[str, Any]
    provider: str
    endpoint: str
    base_url: str
    request_params: dict[str, Any]
    started_at: str
    collected_at: str
    status: str
    http_status: int | None
    provider_code: int | None
    wire_attempts: int
    raw_response: Any
    error: dict[str, Any] | None

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


# Keep ArtistMetadataResult's positional constructor and serialized fields intact.
@dataclass(frozen=True, slots=True)
class _MusicMetadataResult:
    schema_version: int
    collection_id: str
    request_id: str
    attempt: int
    provider: str
    endpoint: str
    base_url: str
    request_params: dict[str, Any]
    started_at: str
    collected_at: str
    status: str
    http_status: int | None
    provider_code: int | None
    wire_attempts: int
    raw_response: Any
    error: dict[str, Any] | None

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TrackMetadataResult(_MusicMetadataResult):
    input_track: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AlbumMetadataResult(_MusicMetadataResult):
    input_album: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LovedTrack:
    artist_name: str
    track_name: str
    loved_at_unix: int | None
    mbid: str | None = None
    artist_mbid: str | None = None
    track_url: str | None = None
    artist_url: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "artist_name": self.artist_name,
            "track_name": self.track_name,
            "loved_at_unix": self.loved_at_unix,
            "mbid": self.mbid,
            "artist_mbid": self.artist_mbid,
            "track_url": self.track_url,
            "artist_url": self.artist_url,
        }
        if include_raw:
            record["raw"] = self.raw
        return record


@dataclass(frozen=True, slots=True)
class UserProfile:
    username: str
    registered_at_unix: int | None
    playcount: int
    artist_count: int | None = None
    album_count: int | None = None
    track_count: int | None = None
    country: str | None = None
    url: str | None = None
    raw: dict[str, Any] | None = None

    def to_record(self, *, include_raw: bool = False) -> dict[str, Any]:
        record = {
            "username": self.username,
            "registered_at_unix": self.registered_at_unix,
            "playcount": self.playcount,
            "artist_count": self.artist_count,
            "album_count": self.album_count,
            "track_count": self.track_count,
            "country": self.country,
            "url": self.url,
        }
        if include_raw:
            record["raw"] = self.raw
        return record
