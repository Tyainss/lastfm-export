import csv
import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import typer

from lastfm_export.cli._common import (
    _write_records_transactionally,
    ensure_overwrite_allowed,
    get_env_or_value,
    infer_format,
)
from lastfm_export.cli.dates import resolve_time_window
from lastfm_export.cli.progress import ProgressReporter
from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import (
    ConfigError,
    LastFMRecentTracksAccessError,
    LastFMProRequiredError,
)
from lastfm_export.integrity import WindowReport
from lastfm_export.io.readers import (
    read_csv_records,
    read_json_records,
    read_ndjson_records,
)
from lastfm_export.pipelines.lastfm_export import (
    VerifiedProgress,
    _boundary_additions,
    _fetch_verified_range,
    collect_verified_scrobbles,
    export_scrobbles,
)

scrobbles_app = typer.Typer(no_args_is_help=True)
_DATED_HISTORY_START = int(datetime(2002, 1, 1, tzinfo=timezone.utc).timestamp())


@scrobbles_app.command("export")
def export_cmd(
    out: Path = typer.Option(..., "--out", help="Output file path."),
    format: Optional[str] = typer.Option(
        None, "--format", help="ndjson | json | csv (default: inferred from --out)."
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Overwrite output file."),
    include_raw: bool = typer.Option(
        False,
        "--include-raw",
        help="Include the original Last.fm track payload in each exported record.",
    ),
    resume: str = typer.Option("auto", "--resume", help="auto | off"),
    from_text: Optional[str] = typer.Option(
        None,
        "--from",
        help="Start date/datetime (UTC). YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS",
    ),
    to_text: Optional[str] = typer.Option(
        None, "--to", help="End date/datetime (UTC). YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"
    ),
    from_unix: Optional[int] = typer.Option(
        None, "--from-unix", help="Inclusive start timestamp (unix seconds, UTC)."
    ),
    dated_only: bool = typer.Option(
        False,
        "--dated-only",
        help="Exclude timestamps before January 1, 2002 UTC.",
    ),
    to_unix: Optional[int] = typer.Option(
        None, "--to-unix", help="Inclusive end timestamp (unix seconds, UTC)."
    ),
    page_size: int = typer.Option(200, "--page-size", help="Last.fm page size."),
    page_limit: Optional[int] = typer.Option(
        None,
        "--page-limit",
        help="Stop after this many pages (fast mode only; useful for sampling).",
    ),
    acquisition_mode: str = typer.Option(
        "verified",
        "--acquisition-mode",
        help="verified | fast (default: verified).",
    ),
    integrity_policy: Optional[str] = typer.Option(
        None,
        "--integrity-policy",
        help="strict | warn (verified mode only; default: strict).",
    ),
    integrity_report: str = typer.Option(
        "auto",
        "--integrity-report",
        help="auto | always | never (default: auto).",
    ),
    progress: str = typer.Option(
        "auto",
        "--progress",
        help="auto | on | off (default: auto).",
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", help="Last.fm API key (default: env LASTFM_API_KEY)."
    ),
    username: Optional[str] = typer.Option(
        None, "--username", help="Last.fm username (default: env LASTFM_USERNAME)."
    ),
    user_agent: str = typer.Option(
        "lastfm-export", "--user-agent", help="HTTP User-Agent header."
    ),
) -> None:
    fmt = infer_format(out, format)
    mode = acquisition_mode.lower()
    if mode not in {"verified", "fast"}:
        raise ConfigError("--acquisition-mode must be 'verified' or 'fast'.")
    if mode == "fast" and integrity_policy is not None:
        raise ConfigError(
            "--integrity-policy is only available with --acquisition-mode verified."
        )
    policy = (integrity_policy or "strict").lower()
    if mode == "verified" and policy not in {"strict", "warn"}:
        raise ConfigError("--integrity-policy must be 'strict' or 'warn'.")
    report_mode = integrity_report.lower()
    if report_mode not in {"auto", "always", "never"}:
        raise ConfigError("--integrity-report must be 'auto', 'always', or 'never'.")
    try:
        progress_reporter = ProgressReporter(progress)
    except ValueError as e:
        raise ConfigError("--progress must be 'auto', 'on', or 'off'.") from e
    if resume.lower() not in {"auto", "off"}:
        raise ConfigError("--resume must be 'auto' or 'off'.")
    if resume.lower() == "off":
        ensure_overwrite_allowed(out=out, fmt=fmt, overwrite=overwrite)
    if mode == "verified" and not 1 <= page_size <= 200:
        raise ConfigError("--page-size must be between 1 and 200 for verified exports.")
    if mode == "verified" and page_limit is not None:
        raise ConfigError("--page-limit is not supported by verified exports.")
    if mode == "fast":
        typer.echo(
            "WARNING: fast acquisition uses unverified sequential Last.fm pagination; "
            "records may be duplicated or omitted.",
            err=True,
        )

    api_key_val = get_env_or_value("LASTFM_API_KEY", api_key)
    username_val = get_env_or_value("LASTFM_USERNAME", username)

    watermark = None
    merge_existing = out.exists() and not overwrite
    existing = None
    if merge_existing and (dated_only or resume.lower() == "auto"):
        existing = _read_existing_records(out, fmt)
        if fmt == "csv" and not existing:
            with out.open(encoding="utf-8", newline="") as stream:
                header = next(csv.reader(stream), [])
            if header and not {"artist_name", "track_name", "timestamp_unix"}.issubset(
                header
            ):
                raise ConfigError("Existing output has no scrobble CSV header.")
        for record in existing:
            ts = record.get("timestamp_unix") if isinstance(record, dict) else None
            if type(ts) is not int and not (
                isinstance(ts, str) and ts.removeprefix("-").isdecimal()
            ):
                raise ConfigError(
                    "Existing output contains a missing or invalid timestamp_unix."
                )
            timestamp = int(ts)
            if dated_only and timestamp < _DATED_HISTORY_START:
                raise ConfigError(
                    "Existing output contains pre-2002 records. Choose a new output file "
                    "or use --overwrite to replace it with a dated-only export."
                )
            if resume.lower() == "auto":
                if any(
                    not isinstance(record.get(key), str) or not record[key].strip()
                    for key in ("artist_name", "track_name")
                ):
                    raise ConfigError(
                        "Existing output contains a missing or invalid artist_name or track_name."
                    )
                if watermark is None or timestamp > watermark:
                    watermark = timestamp

    window = resolve_time_window(
        from_unix=from_unix,
        to_unix=to_unix,
        from_text=from_text,
        to_text=to_text,
    )

    lastfm = LastFMClient(
        api_key=api_key_val, username=username_val, user_agent=user_agent
    )
    snapshot_to = window.to_unix_inclusive
    if snapshot_to is None:
        snapshot_to = int(time.time())
    snapshot_from = window.from_unix
    search_dated = (
        snapshot_from is None
        and snapshot_to >= _DATED_HISTORY_START
        and (dated_only or mode == "verified")
    )
    early_from = None
    dated_from = None
    if search_dated:
        minimum = max(
            _DATED_HISTORY_START, watermark + 1 if watermark is not None else 0
        )
        try:
            if minimum <= snapshot_to:
                dated_from = lastfm.find_oldest_scrobble_unix(
                    from_unix=minimum, to_unix=snapshot_to
                )
        except (LastFMRecentTracksAccessError, LastFMProRequiredError) as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
        snapshot_from = (
            dated_from if dated_from is not None else min(minimum, snapshot_to)
        )
        if not dated_only and (
            watermark is None or watermark < _DATED_HISTORY_START - 1
        ):
            early_from = 0 if watermark is None else max(0, watermark + 1)
    elif snapshot_from is None:
        try:
            snapshot_from = lastfm.get_user_history_start_unix()
        except (LastFMRecentTracksAccessError, LastFMProRequiredError) as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
    if dated_only:
        snapshot_from = max(snapshot_from, _DATED_HISTORY_START)
    if snapshot_from > snapshot_to:
        raise ConfigError("Invalid time window: from is greater than to.")

    check_boundary = (
        mode == "verified"
        and watermark is not None
        and watermark <= snapshot_to
        and (window.from_unix is None or window.from_unix <= watermark)
    )
    action = "Resuming" if watermark is not None else "Starting"
    date_range = _utc_range(snapshot_from, snapshot_to)
    if search_dated and dated_from is None:
        date_range = (
            "no new dated listens in range"
            if watermark is not None
            else "no dated listens in range"
        )
    progress_reporter.start(f"{action} {mode} export for {username_val} | {date_range}")

    def on_window_start(day: date, days_checked: int, tracks_collected: int) -> None:
        progress_reporter.update(
            f"Working: {days_checked} days checked, {tracks_collected} tracks collected; "
            f"fetching {day.isoformat()}"
        )

    def on_window_complete(event: VerifiedProgress) -> None:
        if _is_completed_full_quarter(
            day=event.day, from_unix=snapshot_from, to_unix=snapshot_to
        ):
            progress_reporter.milestone(
                f"Completed {_quarter_label(event.day)}: {event.days_checked} days checked, "
                f"{event.tracks_collected} tracks collected"
            )

    def on_fast_page(page: int, tracks_collected: int) -> None:
        progress_reporter.update(
            f"Working: {page} pages fetched, {tracks_collected} tracks collected"
        )

    def on_window_retry(report: WindowReport) -> None:
        progress_reporter.update(
            f"Rechecking {_utc_range(report.from_unix, report.to_unix)}: "
            "Last.fm returned overlapping pages."
        )

    try:
        scrobbles, reports = [], []
        boundary_failed = False
        if mode == "verified":
            start = (
                max(snapshot_from, watermark + 1)
                if watermark is not None
                else snapshot_from
            )
            if start <= snapshot_to and (not search_dated or dated_from is not None):
                scrobbles, reports = collect_verified_scrobbles(
                    lastfm=lastfm,
                    from_unix=start,
                    to_unix=snapshot_to,
                    page_size=page_size,
                    watermark=watermark,
                    stop_on_violation=policy == "strict",
                    on_window_start=on_window_start,
                    on_window_complete=on_window_complete,
                    on_window_retry=on_window_retry,
                )
            if early_from is not None and (
                policy != "strict" or all(r.ok for r in reports)
            ):
                early = _fetch_verified_range(
                    lastfm=lastfm,
                    from_unix=early_from,
                    to_unix=_DATED_HISTORY_START - 1,
                    page_size=page_size,
                    on_retry=on_window_retry,
                )
                reports.append(early.report)
                if early.report.ok or policy == "warn":
                    scrobbles.extend(early.scrobbles)
            if check_boundary and (policy == "warn" or all(r.ok for r in reports)):
                boundary = _fetch_verified_range(
                    lastfm=lastfm,
                    from_unix=watermark,
                    to_unix=watermark,
                    page_size=page_size,
                    on_retry=on_window_retry,
                )
                reports.append(boundary.report)
                if boundary.report.ok:
                    try:
                        scrobbles.extend(_boundary_additions(existing, boundary))
                    except (KeyError, TypeError, ValueError):
                        boundary.report.violations.append(
                            "Cannot identify saved listens at the resume timestamp"
                        )
                boundary_failed = not boundary.report.ok
        elif not search_dated or dated_from is not None:
            scrobbles = list(
                export_scrobbles(
                    lastfm=lastfm,
                    from_unix=snapshot_from,
                    to_unix=snapshot_to,
                    page_size=page_size,
                    page_limit=page_limit,
                    watermark=watermark,
                    on_page=on_fast_page,
                )
            )
    except (LastFMRecentTracksAccessError, LastFMProRequiredError) as e:
        progress_reporter.close()
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    has_violations = any(not report.ok for report in reports)
    status = (
        "unverified"
        if mode == "fast"
        else "failed"
        if boundary_failed or (has_violations and policy == "strict")
        else "warnings"
        if has_violations
        else "ok"
    )
    strict_failure = status == "failed"
    report_path = Path(f"{out}.integrity.json")
    previous = _previous_violations(report_path) if report_path.exists() else []
    if not merge_existing and not strict_failure:
        previous = []
    should_write_report = (
        strict_failure
        or report_mode == "always"
        or (report_mode == "auto" and has_violations)
    )
    if should_write_report:
        report = {
            "status": "warnings" if previous and status == "ok" else status,
            "current_run_status": status if reports or mode == "fast" else "no_checks",
            "previous_violations": previous,
            "acquisition_mode": mode,
            "from_unix": min((r.from_unix for r in reports), default=snapshot_from),
            "to_unix": snapshot_to,
            "watermark": watermark,
            "windows": [report.to_record() for report in reports],
        }
        if mode == "verified":
            report["integrity_policy"] = policy
        else:
            report["reason"] = (
                "Sequential Last.fm page-number pagination is known to repeat or skip records."
            )
    if strict_failure:
        _write_integrity_report(report_path, report)
        progress_reporter.close()
        if boundary_failed:
            typer.echo(
                "Cannot safely reconcile the resume timestamp. Retry or export to a new file.",
                err=True,
            )
        failed = next(report for report in reports if not report.ok)
        typer.echo(
            f"Could not verify listens for {_utc_range(failed.from_unix, failed.to_unix)}. "
            f"Try running the export again. Output file unchanged. Report: {report_path}",
            err=True,
        )
        raise typer.Exit(code=1)

    if existing is None:
        existing = _read_existing_records(out, fmt) if merge_existing else []
    new_records = [s.to_record(include_raw=include_raw) for s in scrobbles]
    # Preserve legacy NDJSON append behavior outside resume; resume keeps newest rows first.
    records = (
        new_records + existing if watermark is not None else existing + new_records
    )

    progress_reporter.update(f"Writing scrobbles to {out}", force=True)
    _write_records_transactionally(out=out, fmt=fmt, records=records)
    if should_write_report:
        _write_integrity_report(report_path, report)
    elif not merge_existing:
        report_path.unlink(missing_ok=True)
    if previous:
        typer.echo(
            f"Warning: earlier integrity violations remain in {report_path}", err=True
        )

    count = len(scrobbles)
    unit = "scrobble" if count == 1 else "scrobbles"
    summary = f"Completed {mode} export. Saved {count:,} new {unit}."
    if dated_only:
        summary += " Pre-2002 timestamps excluded."
    else:
        early_count = sum(
            scrobble.timestamp_unix < _DATED_HISTORY_START for scrobble in scrobbles
        )
        if early_count:
            summary += f" Includes {early_count:,} with pre-2002 timestamps."
    progress_reporter.finish(summary)
    typer.echo(f"Wrote scrobbles to {out}")
    if has_violations and should_write_report:
        typer.echo(f"Warning: integrity violations recorded in {report_path}", err=True)
    elif has_violations:
        typer.echo(
            "Warning: integrity violations detected; no report was written "
            "(--integrity-report never).",
            err=True,
        )


def _read_existing_records(path: Path, fmt: str) -> list[dict]:
    if fmt == "ndjson":
        return list(read_ndjson_records(path))
    if fmt == "json":
        return list(read_json_records(path))
    if fmt == "csv":
        return list(read_csv_records(path))
    raise ConfigError(f"Unsupported format: {fmt}")


def _previous_violations(path: Path) -> list[dict]:
    """Carry forward warnings about published rows, excluding rejected attempts."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        status = report["status"]
        windows = report["windows"]
        previous = report.get("previous_violations", [])
        if (
            status not in {"ok", "warnings", "failed", "unverified"}
            or not isinstance(windows, list)
            or not isinstance(previous, list)
        ):
            raise ValueError
        for window in previous + windows:
            if not isinstance(window, dict) or not isinstance(
                window.get("violations"), list
            ):
                raise ValueError
        if status == "warnings":
            for window in windows:
                if window["violations"] and window not in previous:
                    previous.append(window)
            if not previous:
                raise ValueError
        return previous
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ConfigError(
            f"Cannot read integrity report {path}. Check or move it before retrying."
        ) from exc


def _write_integrity_report(path: Path, report: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _utc_date(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


def _utc_range(start: int, end: int) -> str:
    first, last = _utc_date(start), _utc_date(end)
    return f"{first} UTC" if first == last else f"{first} to {last} UTC"


def _quarter_label(day: date) -> str:
    return f"{day.year} Q{((day.month - 1) // 3) + 1}"


def _is_completed_full_quarter(*, day: date, from_unix: int, to_unix: int) -> bool:
    quarter_month = ((day.month - 1) // 3) * 3 + 1
    if day != date(day.year, quarter_month, 1):
        return False
    quarter_start = int(
        datetime(day.year, quarter_month, 1, tzinfo=timezone.utc).timestamp()
    )
    next_quarter = (
        datetime(day.year + 1, 1, 1, tzinfo=timezone.utc)
        if quarter_month == 10
        else datetime(day.year, quarter_month + 3, 1, tzinfo=timezone.utc)
    )
    quarter_end = int(next_quarter.timestamp()) - 1
    return from_unix <= quarter_start and to_unix >= quarter_end
