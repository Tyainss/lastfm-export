"""Integrity checks and reports for Last.fm exports."""

from __future__ import annotations

import warnings
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from lastfm_export.models import Scrobble, UserTopAlbum, UserTopArtist, UserTopTrack

RankingPolicy = Literal["strict", "warn"]
Ranked = UserTopArtist | UserTopTrack | UserTopAlbum


@dataclass(frozen=True, slots=True)
class _Occurrence:
    page: int
    position: int
    plays: int
    ids: tuple[str | None, ...]


def ranking_identity(row: Ranked) -> tuple[tuple[str, ...], tuple[str | None, ...]]:
    """Keep exact display names separate from optional corroborating identifiers."""
    raw = row.raw or {}
    names = (row.artist_name,)
    ids = (row.mbid, raw.get("url"))
    if isinstance(row, (UserTopTrack, UserTopAlbum)):
        names += (row.track_name if isinstance(row, UserTopTrack) else row.album_name,)
        ids += (row.artist_mbid, raw.get("artist", {}).get("url"))
    return names, ids


class RankingIntegrity:
    """Check one ranking across pages without retaining full records or changing them."""

    def __init__(self, policy: RankingPolicy, *, recover: bool = False) -> None:
        if policy not in ("strict", "warn"):
            raise ValueError("integrity_policy must be 'strict' or 'warn'")
        self.policy = policy
        self.can_recover = recover
        self.repeat_source: tuple[int, int] | None = None
        self.repeat_error: str | None = None
        self.recovery: str | None = None
        self.previous_plays: int | None = None
        self.seen: dict[tuple[str, ...], list[_Occurrence]] = {}
        self.counts: Counter[str] = Counter()
        self.examples: dict[str, str] = {}

    def _issue(self, reason: str, detail: str, *, warn_only: bool = False) -> None:
        if not warn_only and self.policy == "strict":
            raise ValueError(f"{reason} ({detail}). Ranking may be incomplete.")
        self.counts[reason] += 1
        self.examples.setdefault(reason, detail)

    def check_page(
        self, rows: Sequence[Ranked], page: int, offset: int, aligned: bool = True
    ) -> None:
        # Only a full, consistently paginated ranking can be indexed by rank.
        if not aligned:
            self.can_recover = False
        for position, row in enumerate(rows, offset + 1):
            if row.rank is None:
                self.can_recover = False
            elif row.rank != position:
                self.can_recover = False
                self._issue(
                    "Unexpected rank",
                    f"page {page}, expected {position}, got {row.rank}",
                )
            if self.previous_plays is not None and row.playcount > self.previous_plays:
                self.can_recover = False
                self._issue(
                    "Playcount increased",
                    f"page {page}, row {position}, {self.previous_plays} to {row.playcount}",
                )
            self.previous_plays = row.playcount
            names, ids = ranking_identity(row)
            current = _Occurrence(page, position, row.playcount, ids)
            prior = self.seen.setdefault(names, [])
            if prior:
                self._check_repeat(prior, current)
            if not any(old.ids == ids and old.plays == row.playcount for old in prior):
                prior.append(current)

    def _check_repeat(self, prior: list[_Occurrence], current: _Occurrence) -> None:
        # A conflicting ID on one occurrence must not hide a later matching pair.
        for old in prior:
            if old.page == current.page or old.plays != current.plays:
                continue
            if any(a and b and a != b for a, b in zip(old.ids, current.ids)):
                continue
            reason = "Repeated entry across pages"
            detail = (
                f"pages {old.page} and {current.page}, rows {old.position} and "
                f"{current.position}, playcount {current.plays}"
            )
            source = (old.page, old.plays)
            if self.repeat_source is None:
                self.repeat_source = source
                self.repeat_error = f"{reason} ({detail}). Ranking may be incomplete."
            elif source != self.repeat_source:
                self.can_recover = False
            self._issue(reason, detail, warn_only=self.can_recover)
            break
        else:
            old = prior[0]
            self._issue(
                "Ambiguous repeat",
                f"rows {old.position} and {current.position}, "
                f"playcounts {old.plays} and {current.plays}",
                warn_only=True,
            )

    def report(self, on_warning: Callable[[str], None] | None) -> None:
        """Summarize once after collection, outside API response handling."""
        if not self.counts and not self.recovery:
            return
        summary = ". ".join(
            f"{reason} {count} {'time' if count == 1 else 'times'} "
            f"({self.examples[reason]})"
            for reason, count in self.counts.items()
        )
        message = self.recovery or "Ranking may be incomplete."
        if summary:
            message += f" {summary}. All requested rows retained."
        if on_warning is None:
            warnings.warn(message, stacklevel=3)
        else:
            on_warning(message)


@dataclass(slots=True)
class WindowReport:
    from_unix: int
    to_unix: int
    api_total: int | None = None
    materialized_count: int = 0
    page_count: int = 0
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_record(self) -> dict[str, Any]:
        return {
            "from_unix": self.from_unix,
            "to_unix": self.to_unix,
            "api_total": self.api_total,
            "materialized_count": self.materialized_count,
            "page_count": self.page_count,
            "violations": self.violations,
        }


@dataclass(slots=True)
class WindowResult:
    scrobbles: list[Scrobble]
    report: WindowReport
