from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import typer

from lastfm_export.cli._common import get_env_or_value, infer_format
from lastfm_export.cli.progress import ProgressReporter
from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.clients.musicbrainz import MusicBrainzClient
from lastfm_export.errors import CollectionError, ConfigError
from lastfm_export.io.artist_metadata import load_manifest, read_collection
from lastfm_export.io.readers import (
    read_csv_records,
    read_json_records,
    read_ndjson_records,
)
from lastfm_export.models import AlbumInput, ArtistInput, TrackInput
from lastfm_export.pipelines.metadata import (
    collect_album_metadata,
    collect_track_metadata,
)
from lastfm_export.pipelines.artist_metadata import (
    OPERATIONS,
    CollectionSummary,
    collect_artist_metadata,
)


Output = Annotated[
    Path,
    typer.Option(
        "--out", help="Collection directory. Must be new unless resuming or reusing."
    ),
]
InputFormat = Annotated[
    str | None,
    typer.Option("--in-format", help="json | ndjson | csv, inferred by default."),
]
Resume = Annotated[
    bool,
    typer.Option(
        "--resume", help="Continue an unfinished collection using its stored plan."
    ),
]
Reuse = Annotated[
    bool,
    typer.Option(
        "--reuse", help="Validate a completed collection without making requests."
    ),
]
RetryFailed = Annotated[
    bool,
    typer.Option("--retry-failed", help="Reattempt recorded failures while resuming."),
]
RetryFrom = Annotated[
    Path | None,
    typer.Option(
        "--retry-from",
        help="Create a new collection for failures from a completed source.",
    ),
]
RecoverTail = Annotated[
    bool,
    typer.Option(
        "--recover-tail",
        help="Preserve and remove an incomplete log tail during resume.",
    ),
]
Autocorrect = Annotated[
    bool | None,
    typer.Option(
        "--autocorrect/--no-autocorrect",
        help="Allow Last.fm name correction. Disabled by default.",
    ),
]
Progress = Annotated[str, typer.Option("--progress", help="auto | on | off.")]
ApiKey = Annotated[
    str | None,
    typer.Option("--api-key", help="Last.fm API key. Defaults to LASTFM_API_KEY."),
]


def _summary_line(entity: str, summary: CollectionSummary) -> str:
    return (
        f"{entity.title()} metadata: {summary.total - summary.remaining}/{summary.total} completed; "
        f"attempted={summary.attempted}, skipped={summary.skipped}, "
        f"success={summary.success}, empty={summary.empty}, not_found={summary.not_found}, "
        f"failed={summary.failed}, remaining={summary.remaining}"
    )


def enrich_artists_cmd(
    out: Output,
    in_path: Annotated[
        Path | None,
        typer.Option(
            "--in",
            help="JSON, NDJSON or CSV artist_name and optional artist mbid records.",
        ),
    ] = None,
    in_format: InputFormat = None,
    operation: Annotated[
        list[str] | None,
        typer.Option(
            "--operation",
            help=f"Repeat for each operation: {', '.join(OPERATIONS)}. Default: Last.fm tags and similar artists.",
        ),
    ] = None,
    resume: Resume = False,
    reuse: Reuse = False,
    retry_failed: RetryFailed = False,
    retry_from: RetryFrom = None,
    recover_tail: RecoverTail = False,
    similar_limit: Annotated[
        int | None,
        typer.Option(
            "--similar-limit", help="Number of Last.fm similar artists, default 25."
        ),
    ] = None,
    search_limit: Annotated[
        int | None,
        typer.Option(
            "--search-limit", help="MusicBrainz search candidates, 1-100, default 25."
        ),
    ] = None,
    autocorrect: Autocorrect = None,
    progress: Progress = "auto",
    api_key: ApiKey = None,
    user_agent: Annotated[
        str | None,
        typer.Option(
            "--user-agent",
            help="MusicBrainz requires app/version (contact). Defaults to MUSICBRAINZ_USER_AGENT when needed.",
        ),
    ] = None,
) -> None:
    """Collect artist metadata from Last.fm or MusicBrainz."""
    _run_collection(
        "artist",
        out=out,
        in_path=in_path,
        in_format=in_format,
        operation=operation,
        resume=resume,
        reuse=reuse,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        similar_limit=similar_limit,
        search_limit=search_limit,
        autocorrect=autocorrect,
        progress=progress,
        api_key=api_key,
        user_agent=user_agent,
    )


def enrich_tracks_cmd(
    out: Output,
    in_path: Annotated[
        Path | None,
        typer.Option(
            "--in",
            help="CSV, JSON or NDJSON with artist_name, track_name and optional track_mbid. A supplied MBID takes precedence.",
        ),
    ] = None,
    in_format: InputFormat = None,
    operation: Annotated[
        list[str] | None,
        typer.Option(
            "--operation",
            help="Defaults to lastfm_info. Use lastfm_similar for similar tracks. Repeat --operation with both names to collect both.",
        ),
    ] = None,
    resume: Resume = False,
    reuse: Reuse = False,
    retry_failed: RetryFailed = False,
    retry_from: RetryFrom = None,
    recover_tail: RecoverTail = False,
    similar_limit: Annotated[
        int | None,
        typer.Option(
            "--similar-limit", help="Number of Last.fm similar tracks, default 25."
        ),
    ] = None,
    autocorrect: Autocorrect = None,
    progress: Progress = "auto",
    api_key: ApiKey = None,
    user_agent: Annotated[
        str | None,
        typer.Option("--user-agent", help="User agent for Last.fm requests."),
    ] = None,
) -> None:
    """Collect Last.fm track information with tags, similar tracks or both."""
    _run_collection(
        "track",
        out=out,
        in_path=in_path,
        in_format=in_format,
        operation=operation,
        resume=resume,
        reuse=reuse,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        similar_limit=similar_limit,
        autocorrect=autocorrect,
        progress=progress,
        api_key=api_key,
        user_agent=user_agent,
    )


def enrich_albums_cmd(
    out: Output,
    in_path: Annotated[
        Path | None,
        typer.Option(
            "--in",
            help="CSV, JSON or NDJSON with artist_name, album_name and optional album_mbid. A supplied MBID takes precedence.",
        ),
    ] = None,
    in_format: InputFormat = None,
    operation: Annotated[
        list[str] | None,
        typer.Option(
            "--operation", help="Album information and embedded tags (lastfm_info)."
        ),
    ] = None,
    resume: Resume = False,
    reuse: Reuse = False,
    retry_failed: RetryFailed = False,
    retry_from: RetryFrom = None,
    recover_tail: RecoverTail = False,
    autocorrect: Autocorrect = None,
    progress: Progress = "auto",
    api_key: ApiKey = None,
    user_agent: Annotated[
        str | None,
        typer.Option("--user-agent", help="User agent for Last.fm requests."),
    ] = None,
) -> None:
    """Collect Last.fm album information including available tags and tracklists."""
    _run_collection(
        "album",
        out=out,
        in_path=in_path,
        in_format=in_format,
        operation=operation,
        resume=resume,
        reuse=reuse,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        autocorrect=autocorrect,
        progress=progress,
        api_key=api_key,
        user_agent=user_agent,
    )


def _read_inputs(
    entity: str, path: Path, in_format: str | None
) -> Iterator[ArtistInput | TrackInput | AlbumInput]:
    if not path.is_file():
        raise ConfigError("--in must identify an existing input file")
    fmt = infer_format(path, in_format)
    readers = {
        "json": read_json_records,
        "ndjson": read_ndjson_records,
        "csv": read_csv_records,
    }
    if fmt not in readers:
        raise ConfigError("--in-format must be json, ndjson or csv")
    for record in readers[fmt](path):
        if not isinstance(record, dict):
            raise ConfigError(f"Every {entity} input must be an object")
        if entity == "artist":
            if set(record) - {"artist_name", "mbid"}:
                raise ConfigError(
                    "Artist input accepts only artist_name and optional artist mbid; do not pass scrobble records"
                )
            yield ArtistInput(record.get("artist_name"), record.get("mbid") or None)
            continue
        name, mbid = f"{entity}_name", f"{entity}_mbid"
        if set(record) - {"artist_name", name, mbid}:
            raise ConfigError(
                f"{entity.title()} input accepts only artist_name, {name} and optional {mbid}"
            )
        identifier = record.get(mbid)
        if identifier == "":
            identifier = None
        model = TrackInput if entity == "track" else AlbumInput
        yield model(record.get("artist_name"), record.get(name), identifier)


def _run_collection(
    entity: str,
    *,
    out: Path,
    in_path: Path | None,
    in_format: str | None,
    operation: list[str] | None,
    resume: bool,
    reuse: bool,
    retry_failed: bool,
    retry_from: Path | None,
    recover_tail: bool,
    autocorrect: bool | None,
    progress: str,
    api_key: str | None,
    user_agent: str | None,
    similar_limit: int | None = None,
    search_limit: int | None = None,
) -> None:
    reporter = None
    try:
        reporter = ProgressReporter(progress)
        if resume and reuse:
            raise ConfigError("Choose only one of --resume and --reuse")
        mode = "resume" if resume else "reuse" if reuse else "new"
        inputs = None
        if in_path is not None:
            inputs = list(_read_inputs(entity, in_path, in_format))
        elif in_format is not None:
            raise ConfigError("--in-format requires --in")
        stored = (
            load_manifest(retry_from if retry_from else out)
            if retry_from or resume or reuse
            else None
        )
        if stored and stored["plan"]["settings"].get("entity", "artist") != entity:
            raise ConfigError(f"Expected a collection of {entity}s")
        providers = {"lastfm"}
        if entity == "artist":
            selected = operation
            if selected is None:
                selected = (
                    stored["plan"]["settings"]["operations"]
                    if stored
                    else ["lastfm_tags", "lastfm_similar"]
                )
            if not selected or any(item not in OPERATIONS for item in selected):
                raise ConfigError(f"Select operations from: {', '.join(OPERATIONS)}")
            providers = {item.split("_", 1)[0] for item in selected}
        if retry_from is not None and entity == "artist":
            _, source_results = read_collection(retry_from)
            providers = {
                result.provider
                for result in source_results.values()
                if result.status == "failed"
            }
        lastfm = None
        musicbrainz = None
        if not reuse:
            if "lastfm" in providers:
                lastfm = LastFMClient(
                    api_key=get_env_or_value("LASTFM_API_KEY", api_key),
                    user_agent=user_agent or "lastfm-export",
                    base_url=stored["plan"]["settings"]["lastfm_base_url"]
                    if stored
                    else "https://ws.audioscrobbler.com/2.0/",
                )
            if "musicbrainz" in providers:
                musicbrainz = MusicBrainzClient(
                    user_agent=get_env_or_value("MUSICBRAINZ_USER_AGENT", user_agent),
                    base_url=stored["plan"]["settings"]["musicbrainz_base_url"]
                    if stored
                    else "https://musicbrainz.org/ws/2",
                )
        reporter.start(f"{entity.title()} metadata collection: {out}")
        options = dict(
            out=out,
            operations=operation,
            lastfm=lastfm,
            mode=mode,
            retry_failed=retry_failed,
            retry_from=retry_from,
            recover_tail=recover_tail,
            autocorrect=autocorrect,
            on_result=lambda value: reporter.update(_summary_line(entity, value)),
        )
        if entity == "artist":
            summary = collect_artist_metadata(
                artists=inputs,
                musicbrainz=musicbrainz,
                similar_limit=similar_limit,
                search_limit=search_limit,
                **options,
            )
        elif entity == "track":
            summary = collect_track_metadata(
                tracks=inputs, similar_limit=similar_limit, **options
            )
        else:
            summary = collect_album_metadata(albums=inputs, **options)
    except (ConfigError, ValueError) as exc:
        typer.echo(f"Invalid input/configuration: {exc}", err=True)
        raise typer.Exit(2) from None
    except (CollectionError, OSError) as exc:
        typer.echo(f"Collection failed: {exc}", err=True)
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        typer.echo(
            "Collection interrupted; resume with the same --out and --resume.", err=True
        )
        raise typer.Exit(130) from None
    finally:
        if reporter is not None:
            reporter.close()
    typer.echo(_summary_line(entity, summary))
    if summary.failed:
        raise typer.Exit(1)
