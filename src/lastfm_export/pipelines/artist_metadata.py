from collections.abc import Callable, Iterable
from pathlib import Path

from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.clients.musicbrainz import MusicBrainzClient
from lastfm_export.models import ArtistInput
from lastfm_export.pipelines.metadata import (
    ARTIST_OPERATIONS as OPERATIONS,
    CollectionSummary,
    _collect_metadata,
)

__all__ = ["OPERATIONS", "CollectionSummary", "collect_artist_metadata"]


def collect_artist_metadata(
    *,
    out: Path,
    artists: Iterable[ArtistInput] | None = None,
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
    """Collect independent source snapshots; matching and source preferences belong to callers.

    New collections require inputs. Resume may use the stored plan; explicit inputs
    and settings must match it. Reuse validates a finalized snapshot without requests.
    retry_from selects failed requests from a finalized snapshot into a new directory.
    """
    return _collect_metadata(
        entity="artist",
        inputs=artists,
        out=out,
        operations=operations,
        lastfm=lastfm,
        musicbrainz=musicbrainz,
        similar_limit=similar_limit,
        search_limit=search_limit,
        autocorrect=autocorrect,
        mode=mode,
        retry_failed=retry_failed,
        retry_from=retry_from,
        recover_tail=recover_tail,
        on_result=on_result,
    )
