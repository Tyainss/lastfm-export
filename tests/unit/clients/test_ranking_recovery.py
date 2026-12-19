import pytest
import responses

from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import HttpRequestError
from lastfm_export.ranking_recovery import _plan

URL = "https://ws.audioscrobbler.com/2.0/"


def collect(kind="artist", **kwargs):
    client = LastFMClient(
        api_key="offline-key", username="Listener", user_agent="tests"
    )
    return client.collect_user_ranking(
        f"top_{kind}s", page_size=4, period="6month", **kwargs
    )


def ranking(names, start, kind="artist"):
    rows = []
    for rank, name in enumerate(names, 1):
        row = {
            "name": name,
            "playcount": "2" if rank <= start else "1",
            "@attr": {"rank": str(rank)},
            "url": f"entry/{name}",
        }
        if kind != "artist":
            row["artist"] = {"name": "Artist", "mbid": "id"}
        rows.append(row)
    return rows


def page(rows, number, size, kind="artist", **metadata):
    attrs = {
        "page": str(number),
        "perPage": str(size),
        "total": str(len(rows)),
        "totalPages": str((len(rows) + size - 1) // size),
        "user": "listener",
    }
    block = {
        kind: rows[(number - 1) * size : number * size],
        "@attr": {**attrs, **metadata},
    }
    responses.get(URL, json={f"top{kind}s": block})


def original(rows, kind="artist"):
    for number in range(1, (len(rows) + 3) // 4 + 1):
        page(rows, number, 4, kind)


@pytest.mark.parametrize("kind", ["artist", "track", "album"])
@responses.activate
def test_one_aligned_request_recovers_tied_entries(kind):
    rows = ranking("ABCDEFKLIJKL", 6, kind)
    expected = ranking("ABCDEFGHIJKL", 6, kind)
    expected[6]["image"] = [{"#text": "replacement"}]
    expected[9]["image"] = [{"#text": "overlap only"}]
    original(rows, kind)
    page(expected, 2, 6, kind)
    with pytest.warns(
        UserWarning, match="Replaced ranks 7 to 8 using 1 additional request"
    ):
        result = collect(kind)
    assert [r.raw for r in result] == rows[:6] + expected[6:8] + rows[8:]
    assert len(responses.calls) == 4
    params = responses.calls[-1].request.params
    assert (params["page"], params["limit"], params["period"]) == ("2", "6", "6month")
    assert params["method"] == f"user.getTop{kind.title()}s"


@responses.activate
def test_two_overlapping_requests_and_unrelated_ambiguous_repeat():
    rows = ranking("ABGHEFGHII", 2)
    expected = ranking("ABCDEFGHII", 2)
    original(rows)
    page(expected, 2, 2)
    page(expected, 2, 3)
    messages = []
    result = collect(integrity_policy="warn", on_warning=messages.append)
    assert [r.raw for r in result] == expected
    assert len(messages) == 1
    assert "2 additional requests" in messages[0]
    assert "Ambiguous repeat" in messages[0]
    assert [
        (r.request.params["page"], r.request.params["limit"])
        for r in responses.calls[-2:]
    ] == [("2", "2"), ("2", "3")]


@pytest.mark.parametrize(
    "failure",
    [
        "anchor",
        "plays",
        "rank",
        "missing_rank",
        "lost_identity",
        "original_id",
        "new_repeat",
        "within_page",
        "total",
        "perPage",
        "totalPages",
        "page",
        "short",
    ],
)
@pytest.mark.parametrize("policy", ["strict", "warn"])
@responses.activate
def test_rejected_recovery_never_publishes_a_partial_patch(failure, policy):
    rows = ranking("ABCDEFKLIJKL", 6)
    expected = ranking("ABCDEFGHIJKL", 6)
    attrs = {}
    if failure == "anchor":
        expected[8]["name"] = "changed"
    elif failure == "plays":
        expected[6]["playcount"] = "2"
    elif failure == "rank":
        expected[6]["@attr"]["rank"] = "8"
    elif failure == "missing_rank":
        del expected[6]["@attr"]
    elif failure == "lost_identity":
        rows[7] = ranking("ABCDEFKZIJKL", 6)[7]
    elif failure == "original_id":
        rows[7]["mbid"] = "must survive"
    elif failure == "new_repeat":
        expected = ranking("ABCDEFGJIJKL", 6)
    elif failure == "within_page":
        expected = ranking("ABCDEFGGIJKL", 6)
    elif failure == "short":
        expected.pop()
        attrs["total"] = "12"
    else:
        attrs[failure] = "99"
    original(rows)
    page(expected, 2, 6, **attrs)
    if policy == "strict":
        with pytest.raises(HttpRequestError, match="Repeated entry across pages"):
            collect()
    else:
        with pytest.warns(UserWarning, match="Repeated entry across pages"):
            assert [r.raw for r in collect(integrity_policy="warn")] == rows
    assert len(responses.calls) == 4


@responses.activate
def test_disagreement_between_recovery_pages_discards_both():
    rows = ranking("ABGHEFGH", 2)
    original(rows)
    page(ranking("ABCDEFGH", 2), 2, 2)
    page(ranking("ABCXEFGH", 2), 2, 3)
    with pytest.warns(UserWarning, match="Repeated entry"):
        assert [r.raw for r in collect(integrity_policy="warn")] == rows
    assert len(responses.calls) == 4


@pytest.mark.parametrize("policy", ["strict", "warn"])
@responses.activate
def test_recovery_request_errors_stay_fatal_without_retries(policy):
    original(ranking("ABGHEFGH", 2))
    page(ranking("ABCDEFGH", 2), 2, 2)
    responses.get(URL, status=503)
    with pytest.raises(HttpRequestError):
        collect(integrity_policy=policy)
    assert len(responses.calls) == 4


@pytest.mark.parametrize(
    "names,start,limit",
    [
        ("ABCDEFKLIJKL", 6, 11),  # partial ranking
        ("ABCDGHGH", 4, None),  # tie starts at page boundary
        ("ABCHEFGH", 1, None),  # no overlapping plan
        ("ABCDEFGH", 2, None),  # clean
    ],
)
@responses.activate
def test_skips_recovery_when_not_applicable(names, start, limit):
    rows = ranking(names, start)
    original(rows)
    messages = []
    result = collect(integrity_policy="warn", limit=limit, on_warning=messages.append)
    assert [r.raw for r in result] == rows[:limit]
    assert len(responses.calls) == len(rows) // 4


@pytest.mark.parametrize(
    "problem", ["order", "missing_rank", "multiple_sources", "per_page"]
)
@responses.activate
def test_other_integrity_issues_disable_recovery(problem):
    rows = ranking("ABGHEFGHIJKL", 2)
    if problem == "order":
        rows[0]["@attr"]["rank"] = "2"
    elif problem == "missing_rank":
        del rows[-1]["@attr"]
    elif problem == "multiple_sources":
        rows = ranking("ABGHEFGHIJKF", 2)
    for number in range(1, 4):
        page(rows, number, 4, perPage=3 if problem == "per_page" else 4)
    with pytest.warns(UserWarning, match="Repeated entry"):
        assert [r.raw for r in collect(integrity_policy="warn")] == rows
    assert len(responses.calls) == 3


def test_second_page_can_be_smaller_than_the_region_to_replace():
    assert _plan(51, 55, 5) == [(51, 3), (52, 4)]


def test_plans_for_large_tie():
    assert _plan(4616, 5000, 500) == [(4616, 577)]
    assert _plan(4616, 4750, 250) == [(4616, 8), (4617, 171)]
    assert not _plan(4001, 4500, 500)
