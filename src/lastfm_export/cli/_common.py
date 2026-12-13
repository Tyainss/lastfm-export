import os
from pathlib import Path
from typing import Optional
from uuid import uuid4

from lastfm_export.errors import ConfigError
from lastfm_export.io.sinks import csv_sink, json_sink, ndjson_sink
from lastfm_export.io.state import (
    read_watermark_from_csv,
    read_watermark_from_json,
    read_watermark_from_ndjson,
)


def get_env_or_value(name: str, value: Optional[str]) -> str:
    if value:
        return value
    env = os.getenv(name)
    if env:
        return env
    raise ConfigError(f"Missing required config: {name}")


def infer_format(path: Path, fmt: Optional[str]) -> str:
    if fmt:
        return fmt.lower()
    ext = path.suffix.lower()
    if ext == ".ndjson":
        return "ndjson"
    if ext == ".json":
        return "json"
    if ext == ".csv":
        return "csv"
    raise ConfigError("Could not infer format from file extension. Use --format.")


def read_watermark(path: Path, fmt: str) -> Optional[int]:
    if fmt == "ndjson":
        return read_watermark_from_ndjson(path)
    if fmt == "json":
        return read_watermark_from_json(path)
    if fmt == "csv":
        return read_watermark_from_csv(path)
    return None


def ensure_overwrite_allowed(*, out: Path, fmt: str, overwrite: bool) -> None:
    """
    Enforce predictable output semantics.

    - NDJSON is append-friendly; overwrite controls truncation.
    - JSON/CSV are not append-friendly in this package; overwrite must be True if file exists.
    """
    if not out.exists():
        return
    if overwrite:
        return

    if fmt == "ndjson":
        return

    raise ConfigError(
        f"Output file already exists and format '{fmt}' is not append-friendly. "
        "Use --overwrite to replace it, or choose --format ndjson."
    )


def _write_records_transactionally(
    *, out: Path, fmt: str, records: list[dict], empty_columns: list[str] | None = None
) -> None:
    temporary = out.with_name(f".{out.name}.{uuid4().hex}.tmp")
    try:
        if fmt == "ndjson":
            ndjson_sink(temporary, overwrite=True)(records)
        elif fmt == "json":
            json_sink(temporary, overwrite=True)(records)
        elif fmt == "csv":
            columns = list(dict.fromkeys(key for record in records for key in record))
            csv_sink(temporary, overwrite=True, fieldnames=columns or empty_columns)(
                records
            )
        else:
            raise ConfigError(f"Unsupported format: {fmt}")
        os.replace(temporary, out)
    finally:
        if temporary.exists():
            temporary.unlink()
