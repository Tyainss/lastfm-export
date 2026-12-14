from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import uuid4

from lastfm_export.clients.http import validate_base_url
from lastfm_export.clients.lastfm import (
    LastFMClient,
    artist_metadata_params,
    music_metadata_params,
)
from lastfm_export.clients.musicbrainz import (
    MusicBrainzClient,
    artist_search_params,
)
from lastfm_export.errors import (
    CollectionError,
    ConfigError,
    HttpRequestError,
    LastFMProRequiredError,
)
from lastfm_export.io.artist_metadata import (
    RESULT_TYPES,
    SCHEMA_VERSION,
    CollectionStore,
    load_manifest,
    read_collection,
    request_id,
)
from lastfm_export.models import (
    ArtistInput,
    MetadataResponse,
    AlbumInput,
    TrackInput,
)

ARTIST_OPERATIONS = (
    "lastfm_tags",
    "lastfm_similar",
    "lastfm_info",
    "musicbrainz_lookup",
    "musicbrainz_search",
)


TRACK_OPERATIONS = ("lastfm_info", "lastfm_similar")
ALBUM_OPERATIONS = ("lastfm_info",)
_INPUT_TYPES = {"artist": ArtistInput, "track": TrackInput, "album": AlbumInput}
MetadataInput = ArtistInput | TrackInput | AlbumInput


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True, slots=True)
class CollectionSummary:
    collection_id: str
    total: int
    attempted: int
    skipped: int
    success: int
    empty: int
    not_found: int
    failed: int
    remaining: int
    completed: bool


def _summary(
    manifest: dict[str, Any],
    counts: Counter,
    *,
    attempted: int,
    skipped: int,
) -> CollectionSummary:
    total = len(manifest["plan"]["requests"])
    return CollectionSummary(
        manifest["collection_id"],
        total,
        attempted,
        skipped,
        counts["success"],
        counts["empty"],
        counts["not_found"],
        counts["failed"],
        total - sum(counts.values()),
        manifest["state"] == "completed",
    )


def _artist_params(
    artist: ArtistInput, operation: str, settings: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    if operation.startswith("lastfm_"):
        endpoint = {
            "lastfm_tags": "artist.getTopTags",
            "lastfm_similar": "artist.getSimilar",
            "lastfm_info": "artist.getInfo",
        }[operation]
        params = artist_metadata_params(
            endpoint,
            artist,
            autocorrect=settings["autocorrect"],
            limit=settings["similar_limit"] if operation == "lastfm_similar" else None,
            lang="en" if operation == "lastfm_info" else None,
        )
    elif operation == "musicbrainz_lookup":
        if not artist.mbid:
            raise ConfigError(
                "musicbrainz_lookup requires an accepted artist MBID for every input; use musicbrainz_search separately"
            )
        endpoint = f"artist/{artist.mbid}"
        params = {"inc": "genres+tags+aliases", "fmt": "json"}
    else:
        endpoint = "artist"
        params = artist_search_params(artist.artist_name, settings["search_limit"])
    return endpoint, params


def _make_plan(inputs: list[MetadataInput], settings: dict[str, Any]) -> dict[str, Any]:
    entity = settings.get("entity", "artist")
    if not inputs:
        raise ConfigError(f"At least one {entity} is required")
    operations = settings["operations"]
    allowed = {
        "artist": ARTIST_OPERATIONS,
        "track": TRACK_OPERATIONS,
        "album": ALBUM_OPERATIONS,
    }[entity]
    if not operations or any(operation not in allowed for operation in operations):
        raise ConfigError(f"Select operations from: {', '.join(allowed)}")
    for limit_name in ("similar_limit", "search_limit"):
        if limit_name in settings:
            limit = settings[limit_name]
            if type(limit) is not int or limit < 1:
                raise ConfigError(f"{limit_name} must be a positive integer")
    if settings.get("search_limit", 0) > 100:
        raise ConfigError("search_limit must be at most 100")
    if not isinstance(settings["autocorrect"], bool):
        raise ConfigError("autocorrect must be boolean")
    validate_base_url(settings["lastfm_base_url"])
    if entity == "artist":
        validate_base_url(settings["musicbrainz_base_url"])
    planned = {}
    input_requests = []
    for item in inputs:
        if not isinstance(item, _INPUT_TYPES[entity]):
            raise ConfigError(
                f"{entity}s must contain {_INPUT_TYPES[entity].__name__} objects"
            )
        ids = []
        for operation in operations:
            provider = operation.split("_", 1)[0]
            if isinstance(item, ArtistInput):
                endpoint, params = _artist_params(item, operation, settings)
            else:
                similar = operation == "lastfm_similar"
                endpoint = "track.getSimilar" if similar else f"{entity}.getInfo"
                params = music_metadata_params(
                    endpoint,
                    item,
                    autocorrect=settings["autocorrect"],
                    limit=settings["similar_limit"] if similar else None,
                )
            request = {
                f"input_{entity}": item.to_record(),
                "provider": provider,
                "endpoint": endpoint,
                "base_url": settings[f"{provider}_base_url"],
                "request_params": params,
            }
            identity = request_id(request)
            planned[identity] = {"request_id": identity, "request": request}
            ids.append(identity)
        input_requests.append(ids)
    return {
        "inputs": [item.to_record() for item in inputs],
        "input_requests": input_requests,
        "settings": settings,
        "requests": list(planned.values()),
    }


def _collect_request(
    request: dict[str, Any],
    *,
    lastfm: LastFMClient | None,
    musicbrainz: MusicBrainzClient | None,
) -> MetadataResponse:
    params = request["request_params"]
    if request["endpoint"] == "track.getInfo":
        return lastfm.get_track_info(
            **request["input_track"], autocorrect=bool(params["autocorrect"])
        )
    if request["endpoint"] == "track.getSimilar":
        return lastfm.get_similar_tracks(
            **request["input_track"],
            autocorrect=bool(params["autocorrect"]),
            limit=params["limit"],
        )
    if request["endpoint"] == "album.getInfo":
        return lastfm.get_album_info(
            **request["input_album"], autocorrect=bool(params["autocorrect"])
        )
    artist = request["input_artist"]
    if request["endpoint"] == "artist.getTopTags":
        return lastfm.get_artist_top_tags(
            **artist, autocorrect=bool(params["autocorrect"])
        )
    if request["endpoint"] == "artist.getInfo":
        return lastfm.get_artist_info(
            **artist,
            autocorrect=bool(params["autocorrect"]),
            lang=params["lang"],
        )
    if request["endpoint"] == "artist.getSimilar":
        return lastfm.get_similar_artists(
            **artist, autocorrect=bool(params["autocorrect"]), limit=params["limit"]
        )
    if request["endpoint"] == "artist":
        return musicbrainz.search_artists(artist["artist_name"], limit=params["limit"])
    return musicbrainz.get_artist(artist["mbid"])


def _not_found(entity: str, request: dict[str, Any], exc: HttpRequestError) -> bool:
    if request["provider"] == "musicbrainz":
        return request["endpoint"] != "artist" and exc.status_code == 404
    if entity == "artist" and exc.provider_code == 7:
        return True
    if exc.provider_code != 6 or not isinstance(exc.payload, dict):
        return False
    message = str(exc.payload.get("message", "")).strip().lower()
    return message == f"{entity} not found" or (
        entity == "artist" and message == "the artist you supplied could not be found"
    )


def collect_track_metadata(
    *,
    out: Path,
    tracks: Iterable[TrackInput] | None = None,
    operations: Iterable[str] | None = None,
    lastfm: LastFMClient | None = None,
    similar_limit: int | None = None,
    autocorrect: bool | None = None,
    mode: str = "new",
    retry_failed: bool = False,
    retry_from: Path | None = None,
    recover_tail: bool = False,
    on_result: Callable[[CollectionSummary], None] | None = None,
) -> CollectionSummary:
    """Collect public track info with embedded tags by default.

    Select lastfm_similar explicitly for similarity scores (default limit 25).
    Supply both operations to collect both responses.

    New snapshots require tracks. Resume uses the stored plan and skips durable
    results unless retry_failed is set. Reuse validates a completed snapshot
    offline. Use retry_from with a new output directory to retry failures.
    """
    return _collect_metadata(
        entity="track",
        inputs=tracks,
        out=out,
        operations=operations,
        lastfm=lastfm,
        similar_limit=similar_limit,
        autocorrect=autocorrect,
        mode=mode,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        on_result=on_result,
    )


def collect_album_metadata(
    *,
    out: Path,
    albums: Iterable[AlbumInput] | None = None,
    operations: Iterable[str] | None = None,
    lastfm: LastFMClient | None = None,
    autocorrect: bool | None = None,
    mode: str = "new",
    retry_failed: bool = False,
    retry_from: Path | None = None,
    recover_tail: bool = False,
    on_result: Callable[[CollectionSummary], None] | None = None,
) -> CollectionSummary:
    """Collect public album info including available tags and tracklists.

    New snapshots require albums. Resume uses the stored plan and skips durable
    results unless retry_failed is set. Reuse validates a completed snapshot
    offline. Use retry_from with a new output directory to retry failures.
    """
    return _collect_metadata(
        entity="album",
        inputs=albums,
        out=out,
        operations=operations,
        lastfm=lastfm,
        autocorrect=autocorrect,
        mode=mode,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        on_result=on_result,
    )


def _collect_metadata(
    *,
    out: Path,
    entity: str,
    inputs: Iterable[MetadataInput] | None,
    operations: Iterable[str] | None = None,
    lastfm: LastFMClient | None = None,
    musicbrainz: MusicBrainzClient | None = None,
    similar_limit: int | None = None,
    search_limit: int | None = None,
    autocorrect: bool | None = None,
    mode: str = "new",
    retry_failed: bool = False,
    retry_from: Path | None = None,
    recover_tail: bool = False,
    on_result: Callable[[CollectionSummary], None] | None = None,
) -> CollectionSummary:
    out = Path(out)
    if mode not in {"new", "resume", "reuse"}:
        raise ConfigError("mode must be new, resume or reuse")
    if retry_failed and mode != "resume":
        raise ConfigError("retry_failed requires resume")
    if recover_tail and mode != "resume":
        raise ConfigError("recover_tail requires resume")
    if retry_from is not None and mode != "new":
        raise ConfigError("retry_from requires a new destination")
    stored = None
    if mode != "new" or retry_from is not None:
        if mode == "resume":
            stored = load_manifest(out)
        else:
            stored, latest = read_collection(
                retry_from if retry_from is not None else out
            )
        if stored["plan"]["settings"].get("entity", "artist") != entity:
            raise ConfigError(
                f"Expected collection type {entity}, found another entity type"
            )
        if retry_from is not None and stored["state"] != "completed":
            raise ConfigError("retry_from requires a completed source collection")
        if mode == "reuse" and stored["state"] != "completed":
            raise ConfigError("Only completed collections can be reused")
    if stored:
        settings = dict(stored["plan"]["settings"])
    else:
        settings = {
            "operations": ["lastfm_info"],
            "autocorrect": False,
            "lastfm_base_url": "https://ws.audioscrobbler.com/2.0/",
        }
        if entity == "artist":
            # Keep the original artist settings and request hashes unchanged.
            settings.update(
                operations=["lastfm_tags", "lastfm_similar"],
                search_limit=25,
                musicbrainz_base_url="https://musicbrainz.org/ws/2",
            )
        else:
            settings["entity"] = entity
        if entity != "album":
            settings["similar_limit"] = 25
    if operations is not None:
        settings["operations"] = list(dict.fromkeys(operations))
    for name, value in (
        ("similar_limit", similar_limit),
        ("search_limit", search_limit),
        ("autocorrect", autocorrect),
    ):
        if value is not None:
            settings[name] = value
    for provider, client in (("lastfm", lastfm), ("musicbrainz", musicbrainz)):
        if client is not None:
            settings[f"{provider}_base_url"] = client.base_url
    if inputs is not None:
        items = list(inputs)
    elif stored:
        items = [_INPUT_TYPES[entity](**item) for item in stored["plan"]["inputs"]]
    else:
        items = []
    plan = _make_plan(items, settings)
    if stored and retry_from is None and plan != stored["plan"]:
        # Retry collections can contain a subset of the original operations.
        if (
            settings != stored["plan"]["settings"]
            or plan["inputs"] != stored["plan"]["inputs"]
        ):
            raise ConfigError("Inputs or settings differ from the collection plan")
        plan = stored["plan"]
    if retry_from is not None:
        if (
            inputs is not None
            or operations is not None
            or any(
                value is not None
                for value in (similar_limit, search_limit, autocorrect)
            )
        ):
            raise ConfigError(
                "retry_from uses the source plan; do not supply new inputs or settings"
            )
        if settings != stored["plan"]["settings"]:
            raise ConfigError("Retry clients must use the source API base URLs")
        failed = {
            identity for identity, result in latest.items() if result.status == "failed"
        }
        if not failed:
            raise ConfigError("Source collection has no failed requests")
        plan = {
            **stored["plan"],
            "requests": [
                item
                for item in stored["plan"]["requests"]
                if item["request_id"] in failed
            ],
        }
        pairs = [
            (source, [identity for identity in ids if identity in failed])
            for source, ids in zip(plan["inputs"], plan["input_requests"])
        ]
        plan["inputs"] = [source for source, ids in pairs if ids]
        plan["input_requests"] = [ids for source, ids in pairs if ids]
    if mode == "reuse":
        return _summary(
            stored,
            Counter(result.status for result in latest.values()),
            attempted=0,
            skipped=len(latest),
        )
    if stored and mode == "resume" and stored["state"] == "completed":
        raise ConfigError(
            "Completed collections are read-only; use reuse or a new destination"
        )
    # Missing clients are rejected before a new snapshot is created.
    providers = {item["request"]["provider"] for item in plan["requests"]}
    for provider, client in (("lastfm", lastfm), ("musicbrainz", musicbrainz)):
        if provider in providers and client is None:
            raise ConfigError(f"A configured {provider} client is required")
    if "lastfm" in providers and (not lastfm.api_key or not lastfm.api_key.strip()):
        raise ConfigError("A Last.fm API key is required")
    metadata = {
        "collection_id": str(uuid4()),
        "package_version": version("lastfm-export"),
        "started_at": _utc_now(),
        "completed_at": None,
        "source_results_sha256": stored["results_sha256"]
        if retry_from is not None
        else None,
        "source_collection_id": stored["collection_id"]
        if retry_from is not None
        else None,
    }
    attempted = 0
    with CollectionStore(
        out, mode=mode, plan=plan, metadata=metadata, recover_tail=recover_tail
    ) as store:
        eligible = [
            item
            for item in plan["requests"]
            if item["request_id"] not in store.latest
            or (retry_failed and store.latest[item["request_id"]].status == "failed")
        ]
        skipped = len(plan["requests"]) - len(eligible)
        counts = Counter(result.status for result in store.latest.values())
        for item in eligible:
            identity, request = item["request_id"], item["request"]
            started = _utc_now()
            previous = store.latest.get(identity)
            fatal = False
            reason = "Provider rejected global credentials/configuration"
            try:
                response = _collect_request(
                    request, lastfm=lastfm, musicbrainz=musicbrainz
                )
            except HttpRequestError as exc:
                not_found = _not_found(entity, request, exc)
                status = "not_found" if not_found else "failed"
                raw = exc.payload
                http_status, provider_code, wire_attempts = (
                    exc.status_code,
                    exc.provider_code,
                    exc.attempts,
                )
                error = (
                    None
                    if not_found
                    else {
                        "kind": type(exc).__name__,
                        "message": exc.message,
                        "retryable": exc.retryable,
                        "fatal": exc.fatal,
                    }
                )
                fatal = exc.fatal and not not_found
                if isinstance(exc, LastFMProRequiredError):
                    reason = exc.message
            else:
                status, raw = response.status, response.raw_response
                http_status, provider_code, wire_attempts = (
                    response.http_status,
                    None,
                    response.wire_attempts,
                )
                error = None
            result = RESULT_TYPES[entity](
                SCHEMA_VERSION,
                store.manifest["collection_id"],
                identity,
                previous.attempt + 1 if previous else 1,
                **request,
                started_at=started,
                collected_at=_utc_now(),
                status=status,
                http_status=http_status,
                provider_code=provider_code,
                wire_attempts=wire_attempts,
                raw_response=raw,
                error=error,
            )
            store.append(result)
            if previous is not None:
                counts[previous.status] -= 1
            counts[result.status] += 1
            attempted += 1
            if on_result is not None:
                on_result(
                    _summary(
                        store.manifest,
                        counts,
                        attempted=attempted,
                        skipped=skipped,
                    )
                )
            if fatal:
                raise CollectionError(
                    f"{reason} Failure recorded. "
                    f"failed={sum(result.status == 'failed' for result in store.latest.values())}, "
                    f"remaining={len(plan['requests']) - len(store.latest)}. "
                    "Correct the configuration and resume with retry_failed=True / --retry-failed"
                )
        store.finalize(_utc_now())
        return _summary(store.manifest, counts, attempted=attempted, skipped=skipped)
