import json
import csv
from datetime import datetime, timezone
from pathlib import Path

import pytest

from typer.testing import CliRunner

from lastfm_export.cli.app import app
from lastfm_export.cli.commands_scrobbles import _is_completed_full_quarter
from lastfm_export.integrity import WindowReport, WindowResult
from lastfm_export.models import Scrobble


runner = CliRunner()


class _FakeLastFMClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def get_user_registration_unix(self):
        return 2

    def get_user_history_start_unix(self):
        return 2

    def fetch_recent_tracks_window(self, *, from_unix, to_unix, page_size):
        assert from_unix == to_unix
        artist, title = {0: ("Old", "Old"), 1: ("A", "Old")}.get(
            from_unix, ("A", "Song")
        )
        return WindowResult(
            [Scrobble(artist, title, None, from_unix)],
            WindowReport(from_unix, to_unix, 1, 1, 1),
        )


def test_dated_only_export_bounds_the_history_search(monkeypatch, tmp_path):
    from lastfm_export.cli import commands_scrobbles

    floor = commands_scrobbles._DATED_HISTORY_START
    starts = []

    def history_start(self, *, from_unix, to_unix):
        starts.append(from_unix)
        return from_unix + 1

    def collect(**kwargs):
        assert kwargs["from_unix"] == starts[-1] + 1
        return [Scrobble("A", "Song", None, kwargs["from_unix"])], []

    monkeypatch.setattr(
        _FakeLastFMClient, "find_oldest_scrobble_unix", history_start, raising=False
    )
    monkeypatch.setattr(commands_scrobbles, "LastFMClient", _FakeLastFMClient)
    monkeypatch.setattr(commands_scrobbles, "collect_verified_scrobbles", collect)
    out = tmp_path / "dated.ndjson"
    args = [
        "scrobbles",
        "export",
        "--out",
        str(out),
        "--api-key",
        "test",
        "--username",
        "u",
        "--dated-only",
        "--progress",
        "on",
        "--to-unix",
        str(floor + 100),
    ]
    assert runner.invoke(app, args).exit_code == 0
    assert starts == [floor]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Resuming verified export for u" in result.output
    assert "Pre-2002 timestamps excluded." in result.output
    assert starts == [floor, floor + 2]
    assert [
        json.loads(line)["timestamp_unix"] for line in out.read_text().splitlines()
    ] == [floor + 3, floor + 1]

    # An existing raw export should not silently lose data when changing modes.
    with out.open("a", encoding="utf-8") as stream:
        stream.write('{"timestamp_unix":100}\n')
    before = out.read_bytes()
    result = runner.invoke(app, args)
    assert result.exit_code != 0
    assert "Existing output contains pre-2002 records" in str(result.exception)
    assert out.read_bytes() == before


def test_verified_full_export_fetches_early_records_as_one_range(monkeypatch, tmp_path):
    from lastfm_export.cli import commands_scrobbles

    floor = commands_scrobbles._DATED_HISTORY_START
    cutoff = floor + 1000 * 86_400
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def find_oldest_scrobble_unix(self, *, from_unix, to_unix):
            assert (from_unix, to_unix) == (floor, cutoff)
            return cutoff

        def fetch_recent_tracks_window(self, *, from_unix, to_unix, page_size):
            calls.append((from_unix, to_unix))
            timestamps = [cutoff] if from_unix == cutoff else [99, 99]
            events = [Scrobble("A", "Song", None, seconds) for seconds in timestamps]
            return WindowResult(
                events, WindowReport(from_unix, to_unix, len(events), len(events), 1)
            )

    monkeypatch.setattr(commands_scrobbles, "LastFMClient", Client)
    out = tmp_path / "full.ndjson"
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--api-key",
            "test",
            "--username",
            "u",
            "--to-unix",
            str(cutoff),
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls == [(cutoff, cutoff), (0, floor - 1)]
    assert [
        json.loads(line)["timestamp_unix"] for line in out.read_text().splitlines()
    ] == [cutoff, 99, 99]


def _records():
    return [
        Scrobble(
            artist_name="A",
            track_name="T",
            album_name=None,
            timestamp_unix=1,
            raw={"name": "T"},
        )
    ]


def test_csv_resume_preserves_raw_and_enrichment_columns(monkeypatch, tmp_path):
    out = tmp_path / "history.csv"
    original = {
        "artist_name": "A",
        "track_name": "Old",
        "album_name": "",
        "timestamp_unix": "1",
        "mbid": "",
        "raw": json.dumps({"name": "Old"}),
        "spotify": json.dumps({"spotify_track_id": "existing-id"}),
    }
    with out.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(original))
        writer.writeheader()
        writer.writerow(original)
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )

    def collect(**kwargs):
        assert kwargs["watermark"] == 1
        return [Scrobble("A", "New", None, 2)], [_report()]

    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles", collect
    )
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
            "--api-key",
            "test",
            "--username",
            "u",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code == 0, result.output
    with out.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    assert rows[1] == original
    assert rows[0]["track_name"] == "New"
    assert rows[0]["raw"] == rows[0]["spotify"] == ""


@pytest.mark.parametrize("mode", ["verified", "fast"])
@pytest.mark.parametrize("bounds", [["--from-unix", "86400"], ["--to-unix", "1"]])
def test_invalid_final_bounds_preserve_existing_output(
    monkeypatch, tmp_path, mode, bounds
):
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr("lastfm_export.cli.commands_scrobbles.time.time", lambda: 200)
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles",
        lambda **_: pytest.fail("Invalid bounds must not fetch history"),
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.export_scrobbles",
        lambda **_: pytest.fail("Invalid bounds must not fetch history"),
    )
    out = tmp_path / "existing.ndjson"
    out.write_bytes(b"previous history")
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--overwrite",
            "--api-key",
            "test",
            "--username",
            "u",
            "--progress",
            "off",
            "--acquisition-mode",
            mode,
            *bounds,
        ],
    )
    assert result.exit_code != 0
    assert "from is greater than to" in str(result.exception)
    assert out.read_bytes() == b"previous history"


@pytest.mark.parametrize("mode", ["verified", "fast"])
def test_full_cli_export_includes_listens_before_registration(
    monkeypatch, tmp_path, mode
):
    from lastfm_export.integrity import WindowResult

    class Client:
        def __init__(self, **kwargs):
            pass

        def get_user_registration_unix(self):
            return 100

        def get_user_history_start_unix(self):
            return 1

        def fetch_recent_tracks_window(self, *, from_unix, to_unix, page_size):
            rows = [
                Scrobble("A", str(t), None, t)
                for t in (150, 50)
                if from_unix <= t <= to_unix
            ]
            return WindowResult(
                rows,
                WindowReport(
                    from_unix,
                    to_unix,
                    api_total=len(rows),
                    materialized_count=len(rows),
                    page_count=1,
                ),
            )

        def iter_recent_tracks(self, **kwargs):
            return iter(
                self.fetch_recent_tracks_window(
                    from_unix=kwargs["from_unix"],
                    to_unix=kwargs["to_unix"],
                    page_size=kwargs["page_size"],
                ).scrobbles
            )

    monkeypatch.setattr("lastfm_export.cli.commands_scrobbles.LastFMClient", Client)
    out = tmp_path / "full.ndjson"
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--to-unix",
            "200",
            "--api-key",
            "test",
            "--username",
            "u",
            "--acquisition-mode",
            mode,
            "--progress",
            "off",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [
        json.loads(line)["timestamp_unix"] for line in out.read_text().splitlines()
    ] == [150, 50]


def test_private_history_during_start_probe_keeps_friendly_cli_error(
    monkeypatch, tmp_path
):
    from lastfm_export.errors import LastFMRecentTracksAccessError

    class Client:
        def __init__(self, **kwargs):
            pass

        def find_oldest_scrobble_unix(self, **kwargs):
            raise LastFMRecentTracksAccessError("Hide recent listening information")

    monkeypatch.setattr("lastfm_export.cli.commands_scrobbles.LastFMClient", Client)
    out = tmp_path / "full.ndjson"
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--api-key",
            "test",
            "--username",
            "u",
            "--progress",
            "off",
        ],
    )
    assert result.exit_code == 1
    assert "Hide recent listening information" in result.output
    assert not out.exists()


def _report(*violations: str) -> WindowReport:
    return WindowReport(
        0,
        10,
        api_total=1,
        materialized_count=1,
        page_count=1,
        violations=list(violations),
    )


def _invoke(monkeypatch, out: Path, records, reports, *extra: str):
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles",
        lambda **kwargs: (records, reports),
    )
    return runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
            "--resume",
            "off",
            *extra,
        ],
    )


def _invoke_fast(monkeypatch, out: Path, records, *extra: str):
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.export_scrobbles",
        lambda **kwargs: iter(records),
    )
    return runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
            "--resume",
            "off",
            "--acquisition-mode",
            "fast",
            *extra,
        ],
    )


def test_cli_verified_export_writes_rows_without_report_by_default(
    monkeypatch, tmp_path: Path
):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()])
    assert result.exit_code == 0
    assert json.loads(out.read_text(encoding="utf-8"))["track_name"] == "T"
    assert not Path(f"{out}.integrity.json").exists()


def test_cli_verified_export_always_writes_ok_report(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch, out, _records(), [_report()], "--integrity-report", "always"
    )
    assert result.exit_code == 0
    report = json.loads(Path(f"{out}.integrity.json").read_text(encoding="utf-8"))
    assert report["status"] == "ok"
    assert report["to_unix"] == 10


def test_cli_verified_export_can_include_raw(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()], "--include-raw")
    assert result.exit_code == 0
    assert json.loads(out.read_text(encoding="utf-8"))["raw"] == {"name": "T"}


def test_cli_progress_on_prints_verified_start_and_completion(
    monkeypatch, tmp_path: Path
):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()], "--progress", "on")

    assert result.exit_code == 0
    assert "Starting verified export for u | 1970-01-01 UTC" in result.output
    assert (
        "Completed verified export. Saved 1 new scrobble. Includes 1 with pre-2002 timestamps."
        in result.output
    )


def test_cli_progress_auto_is_quiet_in_test_runner(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()])

    assert result.exit_code == 0
    assert "Starting verified export" not in result.output


def test_cli_strict_failure_preserves_existing_destination(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    out.write_text('{"track_name":"old"}\n', encoding="utf-8")
    result = _invoke(monkeypatch, out, _records(), [_report("exact overlap")])
    assert result.exit_code == 1
    assert json.loads(out.read_text(encoding="utf-8"))["track_name"] == "old"
    report = json.loads(Path(f"{out}.integrity.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"


def test_cli_strict_failure_writes_report_when_report_mode_is_never(
    monkeypatch, tmp_path: Path
):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch,
        out,
        _records(),
        [_report("exact overlap")],
        "--integrity-report",
        "never",
    )
    assert result.exit_code == 1
    assert Path(f"{out}.integrity.json").exists()


def test_cli_warn_publishes_unverified_output(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch,
        out,
        _records(),
        [_report("exact overlap")],
        "--integrity-policy",
        "warn",
    )
    assert result.exit_code == 0
    assert "Warning: integrity violations" in result.output
    report = json.loads(Path(f"{out}.integrity.json").read_text(encoding="utf-8"))
    assert report["status"] == "warnings"


def test_cli_warn_never_suppresses_report(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch,
        out,
        _records(),
        [_report("exact overlap")],
        "--integrity-policy",
        "warn",
        "--integrity-report",
        "never",
    )
    assert result.exit_code == 0
    assert "no report was written" in result.output
    assert not Path(f"{out}.integrity.json").exists()


def test_cli_rejects_unknown_integrity_policy(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch, out, _records(), [_report()], "--integrity-policy", "unsafe"
    )
    assert result.exit_code != 0
    assert "integrity-policy" in str(result.exception)


def test_cli_rejects_unknown_integrity_report_mode(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(
        monkeypatch, out, _records(), [_report()], "--integrity-report", "sometimes"
    )
    assert result.exit_code != 0
    assert "integrity-report" in str(result.exception)


def test_cli_verified_rejects_page_limit(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()], "--page-limit", "1")
    assert result.exit_code != 0
    assert "page-limit" in str(result.exception)


def test_cli_fast_export_is_unverified_and_honors_page_limit(
    monkeypatch, tmp_path: Path
):
    out = tmp_path / "scrobbles.ndjson"
    captured = {}
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.export_scrobbles",
        lambda **kwargs: captured.update(kwargs) or iter(_records()),
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles",
        lambda **kwargs: pytest.fail("fast mode must not use verified acquisition"),
    )

    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
            "--resume",
            "off",
            "--acquisition-mode",
            "fast",
            "--page-limit",
            "3",
        ],
    )

    assert result.exit_code == 0
    assert "WARNING: fast acquisition" in result.output
    assert captured["from_unix"] == 0
    assert captured["to_unix"] == 10
    assert captured["page_limit"] == 3
    assert not Path(f"{out}.integrity.json").exists()


def test_cli_fast_export_always_writes_unverified_report(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke_fast(monkeypatch, out, _records(), "--integrity-report", "always")

    assert result.exit_code == 0
    report = json.loads(Path(f"{out}.integrity.json").read_text(encoding="utf-8"))
    assert report["status"] == "unverified"
    assert report["acquisition_mode"] == "fast"
    assert "repeat or skip" in report["reason"]


def test_cli_fast_progress_on_prints_page_summary(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke_fast(monkeypatch, out, _records(), "--progress", "on")

    assert result.exit_code == 0
    assert "Starting fast export for u | 1970-01-01 UTC" in result.output
    assert "Completed fast export. Saved 1 new scrobble." in result.output


def test_cli_fast_rejects_integrity_policy(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke_fast(monkeypatch, out, _records(), "--integrity-policy", "warn")
    assert result.exit_code != 0
    assert "integrity-policy" in str(result.exception)


def test_cli_rejects_unknown_progress_mode(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    result = _invoke(monkeypatch, out, _records(), [_report()], "--progress", "noisy")
    assert result.exit_code != 0
    assert "progress" in str(result.exception)


def test_completed_quarter_requires_the_full_utc_quarter_in_range():
    quarter_start = int(datetime(2026, 4, 1, tzinfo=timezone.utc).timestamp())
    quarter_end = int(datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp()) - 1

    assert _is_completed_full_quarter(
        day=datetime(2026, 4, 1).date(),
        from_unix=quarter_start,
        to_unix=quarter_end,
    )
    assert not _is_completed_full_quarter(
        day=datetime(2026, 4, 2).date(),
        from_unix=quarter_start,
        to_unix=quarter_end,
    )
    assert not _is_completed_full_quarter(
        day=datetime(2026, 4, 1).date(),
        from_unix=quarter_start + 1,
        to_unix=quarter_end,
    )


def test_cli_freezes_now_and_uses_registration_fallback(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    captured = {}
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr("lastfm_export.cli.commands_scrobbles.time.time", lambda: 99)
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles",
        lambda **kwargs: captured.update(kwargs) or (_records(), [_report()]),
    )
    result = runner.invoke(
        app, ["scrobbles", "export", "--out", str(out), "--resume", "off"]
    )
    assert result.exit_code == 0
    assert captured["from_unix"] == 2
    assert captured["to_unix"] == 99


def test_cli_resume_merges_through_staging(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    out.write_text(
        '{"artist_name":"Old","track_name":"Old","timestamp_unix":0}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.collect_verified_scrobbles",
        lambda **kwargs: (_records(), [_report()]),
    )
    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
        ],
    )
    assert result.exit_code == 0
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [row["track_name"] for row in rows] == ["T", "Old"]


def test_cli_fast_resume_merges_through_staging(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    out.write_text(
        '{"artist_name":"Old","track_name":"Old","timestamp_unix":0}\n',
        encoding="utf-8",
    )
    captured = {}
    monkeypatch.setenv("LASTFM_API_KEY", "k")
    monkeypatch.setenv("LASTFM_USERNAME", "u")
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.LastFMClient", _FakeLastFMClient
    )
    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles.export_scrobbles",
        lambda **kwargs: captured.update(kwargs) or iter(_records()),
    )

    result = runner.invoke(
        app,
        [
            "scrobbles",
            "export",
            "--out",
            str(out),
            "--from-unix",
            "0",
            "--to-unix",
            "10",
            "--acquisition-mode",
            "fast",
        ],
    )

    assert result.exit_code == 0
    assert captured["watermark"] == 0
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [row["track_name"] for row in rows] == ["T", "Old"]


def test_cli_ndjson_append_semantics_remain_transactional(monkeypatch, tmp_path: Path):
    out = tmp_path / "scrobbles.ndjson"
    out.write_text('{"track_name":"Old","timestamp_unix":0}\n', encoding="utf-8")
    result = _invoke(monkeypatch, out, _records(), [_report()])
    assert result.exit_code == 0
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [row["track_name"] for row in rows] == ["Old", "T"]


@pytest.mark.parametrize("suffix", ["ndjson", "json", "csv"])
def test_cli_fast_export_uses_transactional_writer(
    monkeypatch, tmp_path: Path, suffix: str
):
    out = tmp_path / f"scrobbles.{suffix}"
    result = _invoke_fast(monkeypatch, out, _records())
    assert result.exit_code == 0
    assert out.exists()
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize("suffix", ["json", "csv"])
def test_cli_transactional_writer_supports_json_and_csv(
    monkeypatch, tmp_path: Path, suffix: str
):
    out = tmp_path / f"scrobbles.{suffix}"
    result = _invoke(monkeypatch, out, _records(), [_report()])
    assert result.exit_code == 0
    assert out.exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_resume_carries_published_warnings_across_failed_and_clean_runs(
    monkeypatch, tmp_path
):
    out = tmp_path / "history.ndjson"
    sidecar = Path(f"{out}.integrity.json")
    out.write_text('{"artist_name":"A","track_name":"Old","timestamp_unix":1}\n')
    warning = _report("previous problem").to_record()
    sidecar.write_text(json.dumps({"status": "warnings", "windows": [warning]}))
    args = ("--resume", "auto", "--integrity-report", "always", "--from-unix", "2")
    for reports, current in [
        ([_report("failed attempt")], "failed"),
        ([], "ok"),
        ([_report()], "ok"),
    ]:
        result = _invoke(monkeypatch, out, [], reports, *args)
        assert result.exit_code == (1 if current == "failed" else 0)
        data = json.loads(sidecar.read_text())
        assert data["current_run_status"] == (current if reports else "no_checks")
        assert data["status"] == ("failed" if current == "failed" else "warnings")
        assert data["previous_violations"] == [warning]
    result = _invoke(monkeypatch, out, _records(), [_report()], "--overwrite")
    assert result.exit_code == 0
    assert not sidecar.exists()


def test_invalid_report_preserves_output_and_evidence(monkeypatch, tmp_path):
    out = tmp_path / "history.ndjson"
    out.write_text('{"artist_name":"A","track_name":"Old","timestamp_unix":1}\n')
    before = out.read_bytes()
    sidecar = Path(f"{out}.integrity.json")
    sidecar.write_text("{")
    result = _invoke(
        monkeypatch,
        out,
        [],
        [],
        "--resume",
        "auto",
        "--from-unix",
        "2",
        "--integrity-report",
        "always",
    )
    assert result.exit_code != 0
    assert "Cannot read integrity report" in str(result.exception)
    assert sidecar.read_text() == "{"
    assert out.read_bytes() == before


def test_output_failure_preserves_previous_report(monkeypatch, tmp_path):
    out = tmp_path / "history.ndjson"
    sidecar = Path(f"{out}.integrity.json")
    sidecar.write_text(
        json.dumps({"status": "failed", "windows": [_report("old").to_record()]})
    )
    before = sidecar.read_bytes()

    def fail(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "lastfm_export.cli.commands_scrobbles._write_records_transactionally", fail
    )
    result = _invoke(
        monkeypatch, out, _records(), [_report()], "--integrity-report", "always"
    )
    assert isinstance(result.exception, OSError)
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize("fmt", ["ndjson", "csv", "json"])
def test_resume_reconciles_boundary_occurrences_and_is_idempotent(
    monkeypatch, tmp_path, fmt
):
    from lastfm_export.cli import commands_scrobbles as cli

    out = tmp_path / f"history.{fmt}"
    old = Scrobble("Artist", "Track", None, 10, raw={"old": True})
    saved = dict(old.to_record(include_raw=True), spotify={"spotify_track_id": "kept"})
    cli._write_records_transactionally(out=out, fmt=fmt, records=[saved, saved])
    original = cli._read_existing_records(out, fmt)
    calls = []

    def fetch(self, *, from_unix, to_unix, page_size):
        calls.append((from_unix, to_unix))
        events = [Scrobble("Artist", "Track", None, 10)] * 3 + [
            Scrobble("Artist", "Track", "Other", 10)
        ]
        return WindowResult(events, WindowReport(10, 10, 4, 4, 1))

    monkeypatch.setattr(_FakeLastFMClient, "fetch_recent_tracks_window", fetch)
    for _ in range(2):
        result = _invoke(monkeypatch, out, [], [], "--resume", "auto")
        assert result.exit_code == 0, result.exception
        rows = cli._read_existing_records(out, fmt)
        assert len(rows) == 4
        assert rows[-2:] == original
        assert rows[1]["album_name"] == "Other"
    assert calls == [(10, 10), (10, 10)]


@pytest.mark.parametrize("policy", ["strict", "warn"])
def test_changed_boundary_stops_before_publishing_newer_records(
    monkeypatch, tmp_path, policy
):
    out = tmp_path / "history.ndjson"
    out.write_text(json.dumps(Scrobble("A", "Changed", None, 1).to_record()) + "\n")
    before = out.read_bytes()
    result = _invoke(
        monkeypatch,
        out,
        [Scrobble("A", "New", None, 2)],
        [_report()],
        "--resume",
        "auto",
        "--integrity-policy",
        policy,
    )
    assert result.exit_code == 1
    assert "Cannot safely reconcile" in result.output
    assert out.read_bytes() == before
    assert json.loads(Path(f"{out}.integrity.json").read_text())["status"] == "failed"


def test_auto_resume_recovers_same_second_arrival_alongside_new_history(
    monkeypatch, tmp_path
):
    from lastfm_export.cli import commands_scrobbles as cli

    ts = 1700000000
    events = [
        Scrobble("A", name, None, t)
        for name, t in [("new", ts + 1), ("late", ts), ("saved", ts)]
    ]

    class Client(_FakeLastFMClient):
        def find_oldest_scrobble_unix(self, *, from_unix, to_unix):
            assert from_unix == ts + 1
            return ts + 1

        def fetch_recent_tracks_window(self, *, from_unix, to_unix, page_size):
            rows = [s for s in events if from_unix <= s.timestamp_unix <= to_unix]
            return WindowResult(
                rows, WindowReport(from_unix, to_unix, len(rows), len(rows), 1)
            )

    monkeypatch.setattr(cli, "LastFMClient", Client)
    out = tmp_path / "history.json"
    out.write_text(json.dumps([events[-1].to_record()]))
    args = [
        "scrobbles",
        "export",
        "--out",
        str(out),
        "--username",
        "u",
        "--api-key",
        "test",
        "--to-unix",
        str(ts + 1),
    ]
    for _ in range(2):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.exception
        assert json.loads(out.read_text()) == [s.to_record() for s in events]


@pytest.mark.parametrize("suffix", ["json", "csv", "ndjson"])
@pytest.mark.parametrize(
    "bad",
    [
        {"loved_at_unix": 1},
        {"timestamp_unix": "invalid"},
        {"timestamp_unix": 1, "artist_name": ""},
    ],
)
def test_auto_resume_rejects_incompatible_rows(monkeypatch, tmp_path, suffix, bad):
    from lastfm_export.io.sinks import csv_sink, json_sink, ndjson_sink

    path = tmp_path / f"wrong.{suffix}"
    row = {"artist_name": "A", "track_name": "T", **bad}
    {"csv": csv_sink, "json": json_sink, "ndjson": ndjson_sink}[suffix](path)([row])
    before = path.read_bytes()
    result = _invoke(monkeypatch, path, _records(), [_report()], "--resume", "auto")
    assert result.exit_code != 0
    assert "Existing output" in str(result.exception)
    assert path.read_bytes() == before
    assert not Path(f"{path}.integrity.json").exists()


def test_resume_preserves_empty_loved_tracks_csv(monkeypatch, tmp_path):
    out = tmp_path / "loved.csv"
    out.write_text("artist_name,track_name,loved_at_unix\n")
    before = out.read_bytes()
    result = _invoke(monkeypatch, out, _records(), [_report()], "--resume", "auto")
    assert result.exit_code != 0
    assert "scrobble CSV header" in str(result.exception)
    assert out.read_bytes() == before
