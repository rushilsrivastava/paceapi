"""The Lua twin of each built-in algorithm decides exactly as the Python one does.

Each sequence of calls is run twice against one real server: once with the
algorithm as it is, which the store runs as a script, and once with it wrapped
so the store does not recognise it and runs its Python `step` instead. The
decisions and the stored bytes must be the same after every call.
"""

import asyncio
import uuid
from dataclasses import dataclass

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from redis.exceptions import RedisError

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, Bucket
from paceapi.stores.redis import RedisStore
from tests.stores.servers import SERVERS, Counting, Plain, Prefixed, connect

RATES = (Rate(5, 1.0), Rate(3, 10.0), Rate(10, 0.5), Rate(7, 3.3), Rate(1, 60.0), Rate(4, 0.1))
BUILT_IN: tuple[Algorithm, ...] = (FixedWindow(), SlidingWindow(), TokenBucket())


@dataclass(frozen=True)
class Call:
    advance: float
    cost: int
    force: bool
    rates: tuple[int, ...]


def take(advance: float, cost: int, *rates: int) -> Call:
    return Call(advance, cost, force=False, rates=rates)


def forced(advance: float, cost: int, *rates: int) -> Call:
    return Call(advance, cost, force=True, rates=rates)


def calls() -> st.SearchStrategy[list[Call]]:
    advance = st.one_of(
        st.just(0.0),
        st.floats(0.0, 0.2),
        st.floats(0.0, 25.0),
        st.floats(-3.0, 0.0),  # a clock that was set back
        st.sampled_from([0.1, 0.5, 1.0, 3.3, 10.0, 60.0]),  # exactly one period of some rate
    )
    which = st.lists(st.integers(0, len(RATES) - 1), min_size=1, max_size=3, unique=True)
    call = st.builds(
        Call,
        advance=advance,
        cost=st.integers(0, 12),
        force=st.sampled_from([False, False, False, True]),
        rates=which.map(tuple),
    )
    return st.lists(call, min_size=1, max_size=12)


async def compare(server: str, algorithm: Algorithm, script: list[Call]) -> None:
    client = connect(server)
    try:
        try:
            await client.get("paceapi:is-anyone-there")
        except (RedisError, OSError):
            pytest.skip(f"{server} is not running; start it with `just services`")
        counting = Counting(client)
        run = uuid.uuid4().hex
        scripted = Prefixed(RedisStore(counting.as_client()), f"lua-{run}")
        in_python = Prefixed(RedisStore(client), f"python-{run}")
        now = 1_000_000.0
        for call in script:
            now += call.advance
            names = [f"rate{index}" for index in call.rates]
            twins = [Bucket(n, algorithm, RATES[i]) for n, i in zip(names, call.rates, strict=True)]
            plain = [Bucket(b.key, Plain(algorithm), b.rate) for b in twins]
            quick = await scripted.apply(twins, cost=call.cost, force=call.force, now=now)
            careful = await in_python.apply(plain, cost=call.cost, force=call.force, now=now)
            assert quick == careful, (call, now)
            for name in names:
                left = await client.get(scripted.key(name))
                assert left == await client.get(in_python.key(name)), (call, now, name)
        # One round trip a call, and one more if the server had not seen the script.
        assert len(script) <= counting.round_trips <= len(script) + 1
    finally:
        await client.aclose()


@pytest.mark.parametrize("server", sorted(SERVERS))
@pytest.mark.parametrize("algorithm", BUILT_IN, ids=lambda algorithm: algorithm.name)
@settings(max_examples=50, deadline=None)
@given(script=calls())
# Hypothesis finds most of these by itself most of the time. They are too
# important to leave to chance. RATES[0] is 5 a second, RATES[1] is 3 every ten
# seconds and RATES[4] is 1 a minute; time starts on a boundary of every window.
@example(script=[take(0.0, 5, 0), take(0.0, 1, 0)])  # this window is full
@example(script=[take(0.0, 5, 0), take(1.0, 1, 0)])  # the last one was
@example(script=[take(0.0, 5, 0), take(1.5, 3, 0), take(0.1, 2, 0)])  # a bit of each
@example(script=[take(0.0, 5, 0), take(2.5, 1, 0)])  # two windows on
@example(script=[take(0.0, 12, 0)])  # more than the rate ever allows
@example(script=[forced(0.0, 12, 0), take(0.0, 0, 0), take(0.5, 1, 0)])  # in debt
@example(script=[take(0.0, 3, 1), take(-2.0, 1, 1), take(5.0, 1, 1)])  # the clock set back
@example(script=[take(0.0, 2, 1), take(-25.0, 1, 1)])  # and set back a long way
@example(script=[take(0.0, 1, 4), take(0.0, 1, 4, 0), take(0.0, 0, 0)])  # one of two is full
@example(script=[take(0.0, 0, 0, 1, 4)])  # a look at nothing
def test_lua_and_python_agree_after_every_call(
    server: str, algorithm: Algorithm, script: list[Call]
) -> None:
    asyncio.run(compare(server, algorithm, script))
