"""Recover missing entries when tied results span multiple Last.fm pages."""

from collections.abc import Callable

from lastfm_export.integrity import Ranked, RankingIntegrity, ranking_identity


def _plan(start: int, end: int, page_size: int) -> list[tuple[int, int]]:
    """Choose one or two pages covering [start, end) and at least one later row.

    A page can start at a zero-based offset only if its size divides that
    offset. The largest such page leaves the most room for overlap.
    """
    max_size = 2 * page_size
    sizes = range(min(start, max_size), 0, -1)
    first_size = next(size for size in sizes if start % size == 0)
    first_end = start + first_size
    if first_end > end:
        return [(start, first_size)]

    # The second page needs at least one matching row on each side of the gap.
    second = None
    best_overlap = 0
    for size in range(end - first_end + 2, max_size + 1):
        offset = end // size * size
        if offset < start:
            continue
        overlap = min(first_end - offset, offset + size - end)
        if overlap > best_overlap:
            second = (offset, size)
            best_overlap = overlap
    return [(start, first_size), second] if second else []


def _matches(left: Ranked, right: Ranked) -> bool:
    return (
        left.rank == right.rank
        and left.playcount == right.playcount
        and ranking_identity(left) == ranking_identity(right)
    )


def recover_ranking(
    rows: list[Ranked],
    page_size: int,
    integrity: RankingIntegrity,
    fetch: Callable[[int, int], list[Ranked]],
) -> tuple[list[Ranked], RankingIntegrity] | None:
    """Replace tied rows at the end of one page if all checks pass."""
    if not integrity.can_recover or integrity.repeat_source is None:
        return None
    source, plays = integrity.repeat_source
    end = source * page_size
    start = end
    while start > end - page_size and rows[start - 1].playcount == plays:
        start -= 1
    if start in (end - page_size, end):
        return None
    plan = _plan(start, end, page_size)
    if not plan:
        return None

    integrity.recovery = "Could not verify replacement rows. Ranking may be incomplete."
    patch: list[Ranked] = []
    for offset, size in plan:
        block = fetch(offset // size + 1, size)
        if len(block) != min(size, len(rows) - offset):
            return None
        for index, row in enumerate(block, offset):
            if row.rank != index + 1 or row.playcount != rows[index].playcount:
                return None
            if index < start + len(patch):
                if not _matches(row, patch[index - start]):
                    return None
            elif index >= end:
                if not _matches(row, rows[index]):
                    return None
            else:
                patch.append(row)

    # Every original entry must still appear with the same identifiers.
    original = rows[start:end]
    original_names = {ranking_identity(row)[0] for row in original}
    new_names = {ranking_identity(row)[0] for row in patch}
    if len(original_names) != len(original) or len(new_names) != len(original):
        return None
    # Do not introduce a new ambiguous repeat at a different playcount.
    added = new_names - original_names
    if not added or any(name in integrity.seen for name in added):
        return None
    surviving = dict(map(ranking_identity, patch))
    for row in rows[end:]:
        if row.playcount != plays:
            break
        name, ids = ranking_identity(row)
        if name in new_names:
            return None
        if name in original_names:
            surviving[name] = ids
    for row in original:
        name, ids = ranking_identity(row)
        if surviving.get(name) != ids:
            return None

    candidate = rows[:start] + patch + rows[end:]
    checked = RankingIntegrity("strict")
    try:
        for offset in range(0, len(candidate), page_size):
            checked.check_page(
                candidate[offset : offset + page_size], offset // page_size + 1, offset
            )
    except ValueError:
        return None
    checked.recovery = (
        f"Replaced ranks {start + 1} to {end} using {len(plan)} additional "
        f"{'request' if len(plan) == 1 else 'requests'}. Completeness is not guaranteed."
    )
    return candidate, checked
