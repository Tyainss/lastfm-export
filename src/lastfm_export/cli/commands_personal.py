from dataclasses import fields
from pathlib import Path
from typing import Annotated

import typer

from lastfm_export.cli._common import (
    _write_records_transactionally,
    get_env_or_value,
    infer_format,
)
from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import ConfigError, HttpRequestError
from lastfm_export.models import LovedTrack

loved_tracks_app = typer.Typer(no_args_is_help=True)
profile_app = typer.Typer(no_args_is_help=True)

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
        loved_tracks=True,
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
        loved_tracks=False,
    )


def _export(
    out: Path,
    format: str | None,
    overwrite: bool,
    include_raw: bool,
    api_key: str | None,
    username: str | None,
    user_agent: str,
    *,
    loved_tracks: bool,
    page_size: int = 50,
    limit: int | None = None,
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
        if loved_tracks:
            records = [
                track.to_record(include_raw=include_raw)
                for track in client.iter_user_loved_tracks(
                    page_size=page_size, limit=limit
                )
            ]
            if not records and fmt == "csv":
                empty_columns = [
                    f.name for f in fields(LovedTrack) if include_raw or f.name != "raw"
                ]
        else:
            records = [client.get_user_profile().to_record(include_raw=include_raw)]
        _write_records_transactionally(
            out=out, fmt=fmt, records=records, empty_columns=empty_columns
        )
    except (ConfigError, HttpRequestError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"Saved {len(records):,} {'record' if len(records) == 1 else 'records'} to {out}"
    )
