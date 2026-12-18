from dataclasses import fields
from pathlib import Path
from typing import Annotated, Literal

import typer

from lastfm_export.cli._common import (
    _write_records_transactionally,
    get_env_or_value,
    infer_format,
)
from lastfm_export.clients.lastfm import LastFMClient, Ranking, TOP_PERIODS
from lastfm_export.errors import ConfigError, HttpRequestError
from lastfm_export.integrity import RankingPolicy
from lastfm_export.models import LovedTrack, UserTopArtist, UserTopTrack, UserTopAlbum

loved_tracks_app = typer.Typer(no_args_is_help=True)
profile_app = typer.Typer(no_args_is_help=True)

Period = Annotated[
    str,
    typer.Option(help="Last.fm ranking period. Choose from " + ", ".join(TOP_PERIODS)),
]
RankingPageSize = Annotated[int, typer.Option(min=1, help="Results per request.")]
RankingLimit = Annotated[
    int | None, typer.Option(min=1, help="Maximum results to export. Defaults to all.")
]

Output = Annotated[Path, typer.Option("--out", help="Output file path.")]
Format = Annotated[
    str | None,
    typer.Option(
        "--format", help="csv, json or ndjson. Defaults to the file extension."
    ),
]
Overwrite = Annotated[
    bool, typer.Option("--overwrite", help="Replace the existing snapshot.")
]
Raw = Annotated[
    bool, typer.Option("--include-raw", help="Include the original Last.fm record.")
]
ApiKey = Annotated[
    str | None, typer.Option("--api-key", help="Defaults to LASTFM_API_KEY.")
]
Username = Annotated[
    str | None, typer.Option("--username", help="Defaults to LASTFM_USERNAME.")
]


@loved_tracks_app.command("export")
def export_loved_tracks(
    out: Output,
    format: Format = None,
    overwrite: Overwrite = False,
    include_raw: Raw = False,
    api_key: ApiKey = None,
    username: Username = None,
    user_agent: str = "lastfm-export",
    page_size: Annotated[int, typer.Option(min=1, help="Tracks per request.")] = 50,
    limit: Annotated[
        int | None, typer.Option(min=1, help="Maximum tracks to export.")
    ] = None,
) -> None:
    """Save a snapshot of current loved tracks."""
    _export(
        out,
        format,
        overwrite,
        include_raw,
        api_key,
        username,
        user_agent,
        kind="loved_tracks",
        page_size=page_size,
        limit=limit,
    )


@profile_app.command("export")
def export_profile(
    out: Output,
    format: Format = None,
    overwrite: Overwrite = False,
    include_raw: Raw = False,
    api_key: ApiKey = None,
    username: Username = None,
    user_agent: str = "lastfm-export",
) -> None:
    """Save the user's profile and listening statistics."""
    _export(
        out,
        format,
        overwrite,
        include_raw,
        api_key,
        username,
        user_agent,
        kind="profile",
    )


def _ranking_app(kind: Ranking) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True)

    @app.command(
        "export",
        help=(
            f"Save Last.fm's {kind.replace('_', ' ')}. Rankings can change between requests. "
            "For a full ranking, up to two extra requests may resolve repeated entries "
            "where a group with equal playcounts crosses a page boundary."
        ),
    )
    def export_ranking(
        out: Output,
        format: Format = None,
        overwrite: Overwrite = False,
        include_raw: Raw = False,
        api_key: ApiKey = None,
        username: Username = None,
        user_agent: str = "lastfm-export",
        period: Period = "overall",
        page_size: RankingPageSize = 500,
        limit: RankingLimit = None,
        integrity_policy: Annotated[
            RankingPolicy,
            typer.Option(
                help=(
                    "Stop on inconsistent ranks, increasing playcounts or matching "
                    "entries across pages. Use warn to keep the rows with a warning. "
                    "Ambiguous repeats always warn. Only requested rows are checked."
                )
            ),
        ] = "strict",
    ) -> None:
        _export(
            out,
            format,
            overwrite,
            include_raw,
            api_key,
            username,
            user_agent,
            kind=kind,
            period=period,
            page_size=page_size,
            limit=limit,
            integrity_policy=integrity_policy,
        )

    return app


top_artists_app = _ranking_app("top_artists")
top_tracks_app = _ranking_app("top_tracks")
top_albums_app = _ranking_app("top_albums")


def _export(
    out: Path,
    format: str | None,
    overwrite: bool,
    include_raw: bool,
    api_key: str | None,
    username: str | None,
    user_agent: str,
    *,
    kind: Literal["profile", "loved_tracks"] | Ranking,
    period: str = "overall",
    page_size: int = 50,
    limit: int | None = None,
    integrity_policy: RankingPolicy = "strict",
) -> None:
    try:
        fmt = infer_format(out, format)
        if fmt not in {"csv", "json", "ndjson"}:
            raise ConfigError(f"Unsupported format: {fmt}")
        if out.exists() and not overwrite:
            raise ConfigError("Output already exists. Use --overwrite to replace it.")
        client = LastFMClient(
            api_key=get_env_or_value("LASTFM_API_KEY", api_key),
            username=get_env_or_value("LASTFM_USERNAME", username),
            user_agent=user_agent,
        )
        empty_columns = None
        if kind == "profile":
            records = [client.get_user_profile().to_record(include_raw=include_raw)]
        else:
            context = {}
            if kind == "loved_tracks":
                model = LovedTrack
                rows = client.iter_user_loved_tracks(page_size=page_size, limit=limit)
            else:
                if period not in TOP_PERIODS:
                    raise ConfigError(
                        f"Invalid --period. Choose from {', '.join(TOP_PERIODS)}"
                    )
                context = {"period": period}
                model = {
                    "top_artists": UserTopArtist,
                    "top_tracks": UserTopTrack,
                    "top_albums": UserTopAlbum,
                }[kind]
                rows = client.collect_user_ranking(
                    kind,
                    period=period,
                    page_size=page_size,
                    limit=limit,
                    integrity_policy=integrity_policy,
                    on_warning=lambda message: typer.echo(
                        f"Warning: {message}", err=True
                    ),
                )
            records = [
                {**context, **row.to_record(include_raw=include_raw)} for row in rows
            ]
            if not records and fmt == "csv":
                empty_columns = list(context) + [
                    f.name for f in fields(model) if include_raw or f.name != "raw"
                ]
        _write_records_transactionally(
            out=out, fmt=fmt, records=records, empty_columns=empty_columns
        )
    except (ConfigError, HttpRequestError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"Saved {len(records):,} {'record' if len(records) == 1 else 'records'} to {out}"
    )
