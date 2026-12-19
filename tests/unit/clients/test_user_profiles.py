import pytest
import responses

from lastfm_export.clients.http import HttpClient, RetryConfig
from lastfm_export.clients.lastfm import LastFMClient
from lastfm_export.errors import ConfigError, HttpRequestError

URL = "https://ws.audioscrobbler.com/2.0/"
RANKINGS = ["top_artists", "top_tracks", "top_albums"]
OPERATIONS = ["friends", *RANKINGS, "loved_tracks"]


def client(**kwargs):
    return LastFMClient(
        api_key="private-key",
        username="Listener",
        user_agent="tests",
        **kwargs,
    )


def records(operation, **kwargs):
    return getattr(client(), f"iter_user_{operation}")(**kwargs)


def item(name, operation, rank=1):
    result = {"name": name}
    if operation in RANKINGS:
        result.update(playcount="12", mbid="", **{"@attr": {"rank": str(rank)}})
    if operation in ("top_tracks", "top_albums"):
        result["artist"] = {"name": "!!!", "mbid": "id"}
    if operation == "loved_tracks":
        result.update(artist={"name": "!!!"}, date={"uts": "42"})
    return result


FIELDS = {
    "friends": ("friends", "user"),
    "top_artists": ("topartists", "artist"),
    "top_tracks": ("toptracks", "track"),
    "top_albums": ("topalbums", "album"),
    "loved_tracks": ("lovedtracks", "track"),
}


def payload(operation, items, *, page=1, pages=1, total=None):
    container, field = FIELDS[operation]
    return {
        container: {
            field: items,
            "@attr": {
                "user": "listener",
                "page": str(page),
                "totalPages": str(pages),
                "total": str(len(items) if total is None else total),
            },
        }
    }


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_pagination_preserves_names_order_and_raw(operation):
    first = [item("Björk", operation), item("A", operation, 2)]
    last = item("Same spelling", operation, 3)
    responses.get(URL, json=payload(operation, first, pages=2, total=3))
    responses.get(URL, json=payload(operation, last, page=2, pages=2, total=3))

    result = list(records(operation, page_size=2))

    assert [record.raw for record in result] == [*first, last]
    name_field = {
        "friends": "username",
        "top_artists": "artist_name",
        "top_tracks": "track_name",
        "top_albums": "album_name",
        "loved_tracks": "track_name",
    }[operation]
    assert [getattr(record, name_field) for record in result] == [
        "Björk",
        "A",
        "Same spelling",
    ]
    for page, call in enumerate(responses.calls, 1):
        params = call.request.params
        assert params["page"] == str(page)
        assert params["limit"] == "2"
        assert params["user"] == "Listener"
        assert params["method"] == "user.get" + operation.title().replace("_", "")
        if operation == "friends":
            assert params["recenttracks"] == "0"
        elif operation == "loved_tracks":
            assert result[0].loved_at_unix == 42
            assert result[0].artist_name == "!!!"
        else:
            assert params["period"] == "overall"
            assert result[0].playcount == 12
            assert result[0].rank == 1
            assert result[0].mbid is None


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_limit_stops_without_requesting_remaining_pages(operation):
    responses.get(
        URL,
        json=payload(
            operation, [item("A", operation), item("B", operation, 2)], pages=3, total=6
        ),
    )
    responses.get(
        URL,
        json=payload(
            operation,
            [item("C", operation, 3), item("D", operation, 4)],
            page=2,
            pages=3,
            total=6,
        ),
    )
    assert len(list(records(operation, page_size=2, limit=3))) == 3
    assert len(responses.calls) == 2
    assert [call.request.params["limit"] for call in responses.calls] == ["2", "2"]


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_limit_reduces_request_size(operation):
    responses.get(
        URL, json=payload(operation, [item("A", operation)], pages=10, total=10)
    )
    assert len(list(records(operation, page_size=50, limit=1))) == 1
    assert responses.calls[0].request.params["limit"] == "1"


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("pages", [0, 1])
@responses.activate
def test_empty_result(operation, pages):
    responses.get(URL, json=payload(operation, [], pages=pages))
    assert list(records(operation)) == []


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("bad", [None, {}, {"name": " "}, {"name": 7}])
@responses.activate
def test_validates_whole_page_before_yielding(operation, bad):
    responses.get(URL, json=payload(operation, [item("A", operation), bad]))
    with pytest.raises(HttpRequestError):
        next(records(operation, limit=1))


@pytest.mark.parametrize(
    "field, value",
    [
        ("playcount", None),
        ("playcount", -1),
        ("playcount", True),
        ("playcount", "1.5"),
        ("playcount", 1.5),
        ("mbid", 7),
        ("@attr", []),
        ("@attr", {"rank": "0"}),
        ("@attr", {"rank": True}),
        ("@attr", {"rank": -1}),
    ],
)
@responses.activate
def test_invalid_artist_fields(field, value):
    artist = item("A", "top_artists")
    artist[field] = value
    responses.get(URL, json=payload("top_artists", [artist]))
    with pytest.raises(HttpRequestError):
        list(records("top_artists"))


@responses.activate
def test_optional_artist_fields_and_period():
    responses.get(URL, json=payload("top_artists", [{"name": "A", "playcount": 0}]))
    result = list(records("top_artists", period="7day"))
    assert result[0].playcount == 0
    assert result[0].rank is None
    assert result[0].mbid is None
    assert responses.calls[0].request.params["period"] == "7day"


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "field, value",
    [
        ("total", True),
        ("total", "-1"),
        ("totalPages", "1.5"),
        ("totalPages", 0),
        ("page", 2),
        ("user", "someone-else"),
    ],
)
@responses.activate
def test_invalid_pagination_metadata(operation, field, value):
    data = payload(operation, [item("A", operation)])
    next(iter(data.values()))["@attr"][field] = value
    responses.get(URL, json=data)
    with pytest.raises(HttpRequestError):
        list(records(operation))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("failure", ["changed", "empty", "repeated", "short"])
@responses.activate
def test_incomplete_or_unstable_pagination_fails(operation, failure):
    responses.get(
        URL, json=payload(operation, [item("A", operation)], pages=2, total=2)
    )
    second = payload(operation, [item("B", operation)], page=2, pages=2, total=2)
    block = next(iter(second.values()))
    field = FIELDS[operation][1]
    if failure == "changed":
        block["@attr"]["total"] = "3"
    elif failure == "empty":
        block[field] = []
    elif failure == "repeated":
        block[field] = [item("A", operation)]
    else:
        # A stable but incorrect advertised count must fail at the final page.
        responses.reset()
        responses.get(
            URL, json=payload(operation, [item("A", operation)], pages=2, total=3)
        )
        block["@attr"]["total"] = "3"
    responses.get(URL, json=second)
    iterator = records(operation)
    next(iterator)
    with pytest.raises(HttpRequestError):
        next(iterator)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "failure", ["container", "metadata", "total", "records", "missing_records"]
)
@responses.activate
def test_malformed_response_is_not_an_empty_result(operation, failure):
    data = payload(operation, [])
    block = next(iter(data.values()))
    field = FIELDS[operation][1]
    if failure == "container":
        data = {}
    elif failure == "metadata":
        block["@attr"] = None
    elif failure == "total":
        del block["@attr"]["total"]
    elif failure == "records":
        block[field] = ""
    else:
        del block[field]
    responses.get(URL, json=data)
    with pytest.raises(HttpRequestError):
        list(records(operation))


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_preserves_duplicate_records_without_capping_page_size(operation):
    duplicate = item("A", operation)
    duplicate.pop("@attr", None)
    responses.get(URL, json=payload(operation, [duplicate, duplicate]))
    if operation in RANKINGS:
        with pytest.warns(UserWarning, match="Ambiguous repeat"):
            result = list(records(operation, page_size=500))
    else:
        result = list(records(operation, page_size=500))
    assert len(result) == 2
    assert result[0] == result[1]
    assert responses.calls[0].request.params["limit"] == "500"


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "kwargs",
    [
        {"page_size": 0},
        {"page_size": True},
        {"page_size": 1.5},
        {"limit": 0},
        {"limit": True},
        {"limit": -1},
    ],
)
@responses.activate
def test_invalid_arguments_make_no_requests(operation, kwargs):
    with pytest.raises(ValueError):
        list(records(operation, **kwargs))
    assert not responses.calls


@pytest.mark.parametrize("period", ["weekly", None, []])
@pytest.mark.parametrize("operation", RANKINGS)
def test_invalid_period(period, operation):
    with pytest.raises(ValueError):
        list(records(operation, period=period))


@pytest.mark.parametrize("operation", OPERATIONS)
def test_username_is_required(operation):
    missing_user = LastFMClient(api_key="key", user_agent="tests")
    with pytest.raises(ConfigError):
        list(getattr(missing_user, f"iter_user_{operation}")())


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_transient_provider_error_is_retried(operation):
    responses.get(URL, json={"error": 29, "message": "Try again"})
    responses.get(URL, json=payload(operation, []))
    transport = HttpClient(
        user_agent="tests",
        retry=RetryConfig(max_attempts=2, backoff_base_secs=0, jitter_ratio=0),
    )
    assert list(getattr(client(http=transport), f"iter_user_{operation}")()) == []
    assert len(responses.calls) == 2


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_permanent_provider_error_is_redacted(operation):
    responses.get(
        URL,
        json={"error": 10, "message": "Invalid private-key", "api_key": "private-key"},
    )
    with pytest.raises(HttpRequestError) as caught:
        list(records(operation))
    assert caught.value.fatal
    assert "private-key" not in str(caught.value)
    assert "private-key" not in repr(caught.value.payload)
    assert len(responses.calls) == 1


@pytest.mark.parametrize("status", [200, 400])
@responses.activate
def test_empty_friends_error_confirms_user_before_returning_empty(status):
    responses.get(URL, status=status, json={"error": 6, "message": "no such page"})
    responses.get(URL, json={"user": {"name": "listener"}})
    assert list(records("friends")) == []
    assert len(responses.calls) == 2
    assert responses.calls[1].request.params["method"] == "user.getinfo"


@responses.activate
def test_missing_user_is_not_treated_as_empty_friends():
    responses.get(URL, status=400, json={"error": 6, "message": "no such page"})
    responses.get(URL, status=400, json={"error": 6, "message": "User not found"})
    with pytest.raises(HttpRequestError) as caught:
        list(records("friends"))
    assert caught.value.provider_code == 6
    assert caught.value.payload["message"] == "User not found"


@pytest.mark.parametrize("user", [{"name": "other"}, {}, {"name": None}])
@responses.activate
def test_unconfirmed_identity_is_not_treated_as_empty_friends(user):
    responses.get(URL, status=400, json={"error": 6, "message": "no such page"})
    responses.get(URL, json={"user": user})
    with pytest.raises(HttpRequestError) as caught:
        list(records("friends"))
    assert caught.value.payload["message"] == "no such page"


@responses.activate
def test_later_missing_friends_page_remains_an_error():
    responses.get(
        URL, json=payload("friends", [item("A", "friends")], pages=2, total=2)
    )
    responses.get(URL, status=400, json={"error": 6, "message": "no such page"})
    iterator = records("friends", page_size=1)
    assert next(iterator).username == "A"
    with pytest.raises(HttpRequestError):
        next(iterator)
    assert len(responses.calls) == 2


@pytest.mark.parametrize("operation", OPERATIONS)
@responses.activate
def test_other_invalid_parameters_do_not_trigger_empty_friends_handling(operation):
    responses.get(URL, status=400, json={"error": 6, "message": "Invalid parameters"})
    with pytest.raises(HttpRequestError):
        list(records(operation))
    assert len(responses.calls) == 1


@responses.activate
def test_empty_page_error_does_not_hide_user_verification_failure():
    responses.get(URL, status=400, json={"error": 6, "message": "no such page"})
    responses.get(URL, json={"error": 10, "message": "Invalid private-key"})
    with pytest.raises(HttpRequestError) as caught:
        list(records("friends"))
    assert caught.value.fatal
    assert "private-key" not in str(caught.value)
    assert "private-key" not in repr(caught.value.payload)


@responses.activate
def test_top_artists_error_is_not_treated_as_empty_friends():
    responses.get(URL, status=400, json={"error": 6, "message": "no such page"})
    with pytest.raises(HttpRequestError):
        list(records("top_artists"))
    assert len(responses.calls) == 1


@responses.activate
def test_server_error_is_not_treated_as_empty_friends():
    responses.get(URL, status=503, json={"error": 6, "message": "no such page"})
    with pytest.raises(HttpRequestError):
        list(records("friends"))
    assert len(responses.calls) == 1


@responses.activate
def test_profile_record():
    user = {
        "name": "listener",
        "registered": {"unixtime": "123"},
        "playcount": "0",
        "artist_count": "0",
        "album_count": "2",
        "track_count": "3",
        "country": "",
        "url": "link",
        "extra": True,
    }
    responses.get(URL, json={"user": user})
    profile = client().get_user_profile()
    assert profile.to_record() == dict(
        username="listener",
        registered_at_unix=123,
        playcount=0,
        artist_count=0,
        album_count=2,
        track_count=3,
        country=None,
        url="link",
    )
    assert profile.to_record(include_raw=True)["raw"] == user
    assert len(responses.calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "other"},
        {"playcount": True},
        {"track_count": -1},
        {"registered": {"unixtime": "bad"}},
    ],
)
@responses.activate
def test_invalid_profile(bad):
    responses.get(URL, json={"user": {"name": "Listener", "playcount": "2", **bad}})
    with pytest.raises(HttpRequestError):
        client().get_user_profile()


@pytest.mark.parametrize("bad", [{"artist": {}}, {"date": {"uts": "bad"}}, {"mbid": 3}])
@responses.activate
def test_invalid_love(bad):
    responses.get(
        URL, json=payload("loved_tracks", [{**item("x", "loved_tracks"), **bad}])
    )
    with pytest.raises(HttpRequestError):
        list(records("loved_tracks"))


@pytest.mark.parametrize("operation", ["top_tracks", "top_albums"])
@responses.activate
def test_ranking_record(operation):
    row = item("Title", operation)
    responses.get(URL, json=payload(operation, [row]))
    (record,) = records(operation, period="6month")
    assert responses.calls[0].request.params["period"] == "6month"
    assert responses.calls[0].request.params["limit"] == "50"
    assert record.to_record() == {
        "artist_name": "!!!",
        FIELDS[operation][1] + "_name": "Title",
        "playcount": 12,
        "rank": 1,
        "mbid": None,
        "artist_mbid": "id",
    }
    assert record.to_record(include_raw=True)["raw"] == row


@pytest.mark.parametrize("operation", ["top_tracks", "top_albums"])
@pytest.mark.parametrize(
    "bad",
    [
        {"artist": {}},
        {"artist": {"name": "A", "mbid": 3}},
        {"playcount": -1},
        {"@attr": {"rank": 0}},
    ],
)
@responses.activate
def test_invalid_ranking_record(operation, bad):
    responses.get(URL, json=payload(operation, [{**item("Title", operation), **bad}]))
    with pytest.raises(HttpRequestError):
        list(records(operation))


def ranking_pages(operation, *pages):
    total = sum(len(rows) for rows in pages)
    for number, rows in enumerate(pages, 1):
        responses.get(
            URL,
            json=payload(operation, rows, page=number, pages=len(pages), total=total),
        )


@pytest.mark.parametrize("operation", RANKINGS)
@responses.activate
def test_nonadjacent_tied_repeat_with_consecutive_ranks(operation):
    rows = [item(name, operation, i) for i, name in enumerate("ABCDEB", 1)]
    rows[0]["playcount"] = "13"
    rows[-1]["mbid"] = "present-on-one-page-only"
    ranking_pages(operation, rows[:2], rows[2:4], rows[4:])
    iterator = records(operation, page_size=2)
    assert [next(iterator).raw for _ in range(4)] == rows[:4]
    with pytest.raises(HttpRequestError, match="pages 1 and 3, rows 2 and 6"):
        next(iterator)
    assert len(responses.calls) == 3


@pytest.mark.parametrize("operation", RANKINGS)
@responses.activate
def test_warn_preserves_order_and_summarizes_repeats(operation):
    rows = [item(name, operation, i) for i, name in enumerate("ABBA", 1)]
    ranking_pages(operation, rows[:2], rows[2:])
    messages = []
    result = list(
        records(
            operation, page_size=2, integrity_policy="warn", on_warning=messages.append
        )
    )
    assert [row.raw for row in result] == rows
    assert len(messages) == 1
    assert "Repeated entry across pages" in messages[0]
    assert "2 times" in messages[0]


@pytest.mark.parametrize("operation", RANKINGS)
@responses.activate
def test_limit_checks_only_requested_ranking_rows(operation):
    rows = [item(name, operation, i) for i, name in enumerate("ABCA", 1)]
    ranking_pages(operation, rows[:2], rows[2:])
    assert [r.raw for r in records(operation, page_size=2, limit=3)] == rows[:3]


@pytest.mark.parametrize(
    "change, message",
    [
        ({"@attr": {"rank": "1"}}, "Unexpected rank"),
        ({"@attr": {"rank": "3"}}, "Unexpected rank"),
        ({"playcount": "13"}, "Playcount increased"),
    ],
)
@pytest.mark.parametrize("policy", ["strict", "warn"])
@responses.activate
def test_ranking_order_across_pages(change, message, policy):
    operation = "top_artists"
    rows = [item("A", operation), {**item("B", operation, 2), **change}]
    ranking_pages(operation, rows[:1], rows[1:])
    iterator = records(operation, page_size=1, integrity_policy=policy)
    if policy == "strict":
        with pytest.raises(HttpRequestError, match=message):
            list(iterator)
    else:
        with pytest.warns(UserWarning, match=message):
            assert [row.raw for row in iterator] == rows


@pytest.mark.parametrize("field", ["mbid", "url", "playcount"])
@responses.activate
def test_conflicting_repeat_only_warns(field):
    op = "top_artists"
    first, second = item("A", op), item("A", op, 2)
    first[field], second[field] = "12", "11"
    ranking_pages(op, [first], [second])
    with pytest.warns(UserWarning, match="Ambiguous repeat"):
        assert len(list(records(op, page_size=1))) == 2


@pytest.mark.parametrize("operation", ["top_albums", "top_tracks"])
@responses.activate
def test_artist_is_part_of_ranking_identity(operation):
    rows = [item("Title", operation, i) for i in range(1, 4)]
    rows[1]["artist"]["name"] = "Other"
    rows[2]["artist"]["mbid"] = "different"
    ranking_pages(operation, *[[row] for row in rows])
    with pytest.warns(UserWarning, match="rows 1 and 3"):
        assert len(list(records(operation, page_size=1))) == 3


@responses.activate
def test_conflicting_id_does_not_mask_later_matching_pair():
    op = "top_artists"
    rows = [{**item("A", op, i), "mbid": mbid} for i, mbid in enumerate("abb", 1)]
    ranking_pages(op, *[[row] for row in rows])
    with pytest.raises(HttpRequestError, match="pages 2 and 3"):
        list(records(op, page_size=1))


@pytest.mark.parametrize("operation", RANKINGS)
@responses.activate
def test_warn_keeps_repeated_page_fatal(operation):
    row = item("A", operation)
    ranking_pages(operation, [row], [row])
    with pytest.raises(HttpRequestError, match="Repeated page"):
        list(records(operation, page_size=1, integrity_policy="warn"))


@responses.activate
def test_invalid_integrity_policy_before_requests():
    with pytest.raises(ValueError, match="integrity_policy"):
        list(records("top_artists", integrity_policy="ignore"))
    assert not responses.calls
