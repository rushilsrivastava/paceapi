"""What HTTP says about caching, as far as a kept response needs it."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.cache._http import (
    Asked,
    asked,
    cache_control,
    cache_status,
    etag,
    not_modified,
    vary,
)


@pytest.mark.parametrize(
    ("cache_control_lines", "expected"),
    [
        ([], Asked(anew=False, unkept=False)),
        (["max-age=60"], Asked(anew=False, unkept=False)),
        (["no-cache"], Asked(anew=True, unkept=False)),
        (["No-Cache"], Asked(anew=True, unkept=False)),  # names are without case
        (["no-store"], Asked(anew=True, unkept=True)),
        (["max-age=0"], Asked(anew=True, unkept=False)),  # what a browser sends on reload
        (["max-age=00"], Asked(anew=True, unkept=False)),
        (['max-age="0"'], Asked(anew=True, unkept=False)),  # a quoted value is read all the same
        (["max-age=soon"], Asked(anew=True, unkept=False)),  # not a number: taken as none at all
        (["max-age"], Asked(anew=True, unkept=False)),
        (["max-stale=5, min-fresh=3"], Asked(anew=False, unkept=False)),
        (["private, no-cache"], Asked(anew=True, unkept=False)),
        (["  no-cache  ,max-age=5"], Asked(anew=True, unkept=False)),
        (["max-age=5", "no-store"], Asked(anew=True, unkept=True)),  # several lines are one list
        (['no-cache="set-cookie, x"'], Asked(anew=True, unkept=False)),
        # A quoted string can hold a comma and an escaped quote, and is one value.
        (['ext="a, no-store, b"'], Asked(anew=False, unkept=False)),
        (['ext="a \\", no-store"'], Asked(anew=False, unkept=False)),
        (["x-no-store, no-storey"], Asked(anew=False, unkept=False)),  # other names
        ([",, ,"], Asked(anew=False, unkept=False)),
        (["=5, no-cache"], Asked(anew=True, unkept=False)),  # nonsense is passed over
        (['ext="never closed, no-store'], Asked(anew=False, unkept=False)),
    ],
)
def test_what_a_request_asks_of_a_cache(cache_control_lines: list[str], expected: Asked) -> None:
    assert asked(cache_control_lines) == expected


def test_a_number_too_long_to_be_one_is_read_all_the_same() -> None:
    # Python will not turn five thousand digits into a number. Any client can send them.
    assert asked(["max-age=" + "9" * 5000]) == Asked(anew=False, unkept=False)
    assert asked(["max-age=" + "0" * 5000]) == Asked(anew=True, unkept=False)


def test_pragma_is_read_only_when_there_is_no_cache_control() -> None:
    # RFC 9111, 5.4: for the clients that say it the old way.
    assert asked([], ["no-cache"]) == Asked(anew=True, unkept=False)
    assert asked([], ["No-Cache"]) == Asked(anew=True, unkept=False)
    assert asked([], ["something-else"]) == Asked(anew=False, unkept=False)
    assert asked(["max-age=60"], ["no-cache"]) == Asked(anew=False, unkept=False)


@given(st.lists(st.text(max_size=40), max_size=4), st.lists(st.text(max_size=20), max_size=2))
def test_no_header_a_client_can_send_is_an_error(lines: list[str], pragma: list[str]) -> None:
    assert isinstance(asked(lines, pragma), Asked)


def test_an_etag_is_made_from_the_bytes() -> None:
    strong, weak = etag(b"hello", weak=False), etag(b"hello", weak=True)
    assert strong.startswith('"')
    assert strong.endswith('"')
    assert len(strong) == 34  # 32 hex digits between the quotes
    assert weak == f"W/{strong}"
    assert etag(b"hello", weak=False) == strong
    assert etag(b"hullo", weak=False) != strong


@pytest.mark.parametrize(
    ("if_none_match", "current", "same"),
    [
        ([], '"a"', False),
        (['"a"'], '"a"', True),
        (['"b"'], '"a"', False),
        (['W/"a"'], '"a"', True),  # compared weakly: RFC 9110, 13.1.2
        (['"a"'], 'W/"a"', True),
        (['W/"a"'], 'W/"a"', True),
        (['"b", "a"'], '"a"', True),
        (['"b"', 'W/"a"'], '"a"', True),  # several lines are one list
        (['"b","c"'], '"a"', False),
        (["*"], '"a"', True),
        ([" * "], '"a"', True),
        (['"a,b", "c"'], '"a"', False),  # a comma inside a tag is part of it
        (['"a,b"'], '"a,b"', True),
        (["a"], '"a"', False),  # not a tag at all
        (['w/"a"'], '"a"', False),  # the W is a capital
        (['"A"'], '"a"', False),
    ],
)
def test_whether_what_the_client_has_is_what_would_be_sent(
    if_none_match: list[str], current: str, *, same: bool
) -> None:
    assert not_modified(if_none_match, current) is same


@given(st.lists(st.text(max_size=40), max_size=3))
def test_no_validator_a_client_can_send_is_an_error(lines: list[str]) -> None:
    assert not_modified(lines, '"a"') in {True, False}


def test_what_the_client_is_told_about_keeping_a_response() -> None:
    assert cache_control(private=False, client_ttl=None) is None
    assert cache_control(private=True, client_ttl=None) == "private"
    assert cache_control(private=False, client_ttl=30) == "max-age=30"
    assert cache_control(private=True, client_ttl=30) == "private, max-age=30"
    assert cache_control(private=False, client_ttl=0) == "max-age=0"
    assert cache_control(private=False, client_ttl=59.9) == "max-age=59"  # never longer than asked


def test_the_headers_a_response_varies_by_are_added_to_what_is_there() -> None:
    assert vary(None, []) is None
    assert vary("Accept", []) == "Accept"
    assert vary(None, ["Accept-Language"]) == "Accept-Language"
    assert vary("Accept", ["Accept-Language"]) == "Accept, Accept-Language"
    assert vary("accept-language, Origin", ["Accept-Language", "X-Tenant"]) == (
        "accept-language, Origin, X-Tenant"
    )
    assert vary("*", ["Accept-Language"]) == "*"
    assert vary(None, ["Accept", "accept"]) == "Accept"


def test_how_a_response_was_come_by_is_said_as_rfc_9211_says_it() -> None:
    assert cache_status("hit", ttl=41.9) == "paceapi; hit; ttl=41"
    assert cache_status("hit", ttl=-3) == "paceapi; hit; ttl=0"
    assert cache_status("miss", stored=True) == "paceapi; fwd=miss; stored"
    assert cache_status("miss") == "paceapi; fwd=miss"
    assert cache_status("request", stored=True) == "paceapi; fwd=request; stored"
    assert cache_status("request") == "paceapi; fwd=request"
    assert cache_status("bypass") == "paceapi; fwd=bypass"
    # Each cache adds itself after those the response has passed already (RFC 9211, 2).
    assert (
        cache_status("bypass", before="ExampleCDN; hit") == "ExampleCDN; hit, paceapi; fwd=bypass"
    )
