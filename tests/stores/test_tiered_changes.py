"""A tiered store while the store behind is slow, fails, or is changed by this process."""

import asyncio
from collections.abc import Coroutine, Sequence
from typing import cast

import pytest

from paceapi import MemoryStore
from paceapi.stores.caching import Entry, SweepingStore
from paceapi.stores.tiered import TieredStore
from tests.stores.test_tiered import Behind, T, kept

pytestmark = pytest.mark.anyio


class LostError(Exception):
    """The answer never came back, though the store behind did as it was asked."""


class Slow:
    """A memory store that can hold a call up before or after it lands, or lose its answer."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.before: dict[str, asyncio.Event] = {}
        self.hold: dict[str, asyncio.Event] = {}
        self.lose: set[str] = set()

    async def _on_its_way(self, call: str) -> None:
        if call in self.before:
            await self.before[call].wait()

    async def _after(self, call: str) -> None:
        if call in self.hold:
            await self.hold[call].wait()
        if call in self.lose:
            raise LostError

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        found = await self.inner.read(key, tokens, now=now)
        await self._after("read")
        return found

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None = None,
    ) -> bool:
        await self._on_its_way("write")
        done = await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )
        await self._after("write")
        return done

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self._on_its_way("remove")
        await self.inner.remove(key, renew=renew)
        await self._after("remove")

    async def replace(self, token: str) -> None:
        await self._on_its_way("replace")
        await self.inner.replace(token)
        await self._after("replace")

    async def sweep(self, prefix: str) -> int:
        await self._on_its_way("sweep")
        removed = await self.inner.sweep(prefix)
        await self._after("sweep")
        return removed


async def same_as_behind(store: TieredStore, behind: Slow, key: str = "c:a") -> None:
    """What the tiered store gives is what the store behind holds."""
    entry, current = await store.read(key, T, now=1000.0)
    truth, tokens = await behind.inner.read(key, T, now=1000.0)
    given = entry.value if entry is not None and entry.tokens == current else None
    held = truth.value if truth is not None and truth.tokens == tokens else None
    assert given == held


async def test_a_write_that_was_on_its_way_when_something_changed_is_not_remembered() -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    _, seen = await store.read("c:a", T, now=1000.0)
    held = behind.hold["write"] = asyncio.Event()
    writing = asyncio.create_task(
        store.write("c:a", b"one", tokens=T, seen=seen, ttl=60.0, now=1000.0)
    )
    await asyncio.sleep(0)  # kept by the store behind, and its answer on the way
    del behind.hold["write"]
    await store.replace("t:user")  # invalidated meanwhile, by this process
    held.set()
    assert await writing is True
    await same_as_behind(store, behind)


@pytest.mark.parametrize("change", ["set", "remove"])
async def test_a_read_on_its_way_when_its_own_key_was_changed_is_not_remembered(
    change: str,
) -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(behind.inner)
    held = behind.hold["read"] = asyncio.Event()
    reading = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)  # has the old value in hand
    del behind.hold["read"]
    if change == "set":  # with no token renewed: the key alone says it changed
        await store.write("c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0)
    else:
        await store.remove("c:a")
    held.set()
    await reading
    await same_as_behind(store, behind)


@pytest.mark.parametrize("change", ["write", "remove", "replace", "sweep"])
@pytest.mark.parametrize("how", ["raises", "times out"])
async def test_a_change_whose_answer_never_came_is_a_change_all_the_same(
    change: str, how: str
) -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store)  # remembered
    if how == "raises":
        behind.lose.add(change)
    else:
        behind.hold[change] = asyncio.Event()

    async def changed() -> None:
        if change == "write":
            await store.write(
                "c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user"
            )
        elif change == "remove":
            await store.remove("c:a", renew="t:user")
        elif change == "replace":
            await store.replace("t:user")
        else:
            await cast("SweepingStore", store).sweep("c:")

    with pytest.raises((LostError, TimeoutError)):
        async with asyncio.timeout(0.05):
            await changed()
    behind.hold.clear()
    behind.lose.clear()
    await same_as_behind(store, behind)


async def test_a_name_changed_again_is_the_last_to_be_forgotten() -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0, max_entries=3)
    await store.replace("t:user")
    await kept(store)  # under "t" and "t:user", and remembered
    await store.replace("t:other:1")
    await store.replace("t:user")  # again: the copy is out of date
    await store.replace("t:other:2")  # the oldest change is forgotten
    await store.replace("t:other:3")  # and the next
    await same_as_behind(store, behind)


async def test_no_more_changes_are_remembered_than_copies_when_each_is_to_two_names() -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0, max_entries=5)
    await kept(store)
    for number in range(50):  # a set that renews a token changes two names
        key, token = f"c:{number}", f"t:{number}"
        await store.write(key, b"v", tokens=[token], seen=None, ttl=60.0, now=1000.0, renew=token)
    assert len(vars(store)["_changed"]) == 5  # the bound is all there is to see


async def test_a_read_on_its_way_through_a_sweep_stays_unbelieved_after_the_next_change() -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0, max_entries=2)
    await kept(behind.inner)
    await store.replace("t:other:1")
    await store.replace("t:other:2")
    held = behind.hold["read"] = asyncio.Event()
    reading = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)  # has the value in hand
    del behind.hold["read"]
    assert await cast("SweepingStore", store).sweep("c:") == 1
    held.set()
    await reading
    await store.replace("t:other:3")  # pushes an older change out of memory
    await same_as_behind(store, behind)


async def test_a_copy_is_not_gone_by_at_a_time_before_it_was_read() -> None:
    # A clock that is put right steps back. A copy read at a later time than now cannot be
    # shown to be within its time, and for five minutes would be gone by as if it were.
    behind = Slow()
    store = TieredStore(behind, local_ttl=2.0)
    await kept(behind.inner, "c:read")
    await store.read("c:read", T, now=1000.0)  # remembered by a read
    await kept(store, "c:written")  # and by a write
    await behind.inner.replace("t:user")  # another process invalidates
    for key in ("c:read", "c:written"):
        entry, current = await store.read(key, T, now=700.0)
        assert entry is not None
        assert entry.tokens != current  # asked of the store behind, which says so


async def test_a_name_changed_again_takes_its_place_among_the_newest_changes() -> None:
    # Left in its old place it would be the next to be forgotten, and every copy older
    # than its last change would be asked for again for nothing.
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0, max_entries=3)
    await store.replace("t:other:1")
    await kept(store)
    await store.replace("t:other:2")
    await store.replace("t:other:1")  # again
    await store.replace("t:other:3")  # one change too many to remember: the oldest goes
    before = behind.reads
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert entry.tokens == current
    assert behind.reads == before  # from memory: nothing it is filed under has changed


@pytest.mark.parametrize("how", ["removed here", "gone from the store behind"])
async def test_a_copy_that_is_no_more_use_makes_room_at_once(how: str) -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=2.0, max_entries=2)
    await kept(store, "c:b")
    await kept(store, "c:a")
    if how == "removed here":
        await store.remove("c:a")
    else:
        await behind.inner.remove("c:a")  # by another process
        assert (await store.read("c:a", T, now=1002.0))[0] is None  # asked for when its time is up
    await kept(store, "c:c")  # the second copy, and not a third
    before = behind.reads
    for key in ("c:b", "c:c"):
        assert (await store.read(key, T, now=1000.0))[0] is not None
    assert behind.reads == before


async def test_a_copy_remembered_again_is_the_last_to_make_room() -> None:
    # Two reads of one value on their way at once: the second to come back remembers it
    # again, and it is then the newest copy and not the oldest.
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0, max_entries=2)
    for key in ("c:a", "c:b", "c:c"):
        await kept(behind.inner, key)
    first = behind.hold["read"] = asyncio.Event()
    one = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)
    second = behind.hold["read"] = asyncio.Event()
    two = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)
    del behind.hold["read"]
    first.set()
    await one
    await store.read("c:b", T, now=1000.0)
    second.set()
    await two  # remembered again, after the other
    await store.read("c:c", T, now=1000.0)  # one too many: the other makes room
    await behind.inner.replace("t:user")  # so that what is read from behind can be told
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert entry.tokens == current  # from memory still


@pytest.mark.parametrize("change", ["write", "remove", "replace", "sweep"])
async def test_a_copy_is_gone_by_no_more_from_the_moment_a_change_is_asked_for(change: str) -> None:
    # The store behind has made the change and has not yet answered. Whoever reads in
    # that moment, in this same process, must not be given the copy from before it.
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store)  # remembered
    held = behind.hold[change] = asyncio.Event()
    asked: Coroutine[object, object, object]
    if change == "write":
        asked = store.write(
            "c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user"
        )
    elif change == "remove":
        asked = store.remove("c:a", renew="t:user")
    elif change == "replace":
        asked = store.replace("t:user")
    else:
        asked = cast("SweepingStore", store).sweep("c:")
    changing = asyncio.ensure_future(asked)
    await asyncio.sleep(0)  # made by the store behind, and its answer on the way
    del behind.hold[change]
    await same_as_behind(store, behind)
    held.set()
    await changing
    await same_as_behind(store, behind)


async def test_a_value_written_under_seen_tokens_is_still_remembered_at_once() -> None:
    # A change is counted when it is asked for and again when it is answered. The copy a
    # write leaves is as new as the second, or it would never be gone by.
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store)
    before = behind.reads
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert entry.tokens == current
    assert behind.reads == before  # from memory


def test_a_tiered_store_is_not_put_over_another() -> None:
    # Each would go by its copy for its own time: a change could go unseen for both.
    inner = TieredStore(Behind(), local_ttl=2.0)
    with pytest.raises(TypeError, match="store is a TieredStore already"):
        TieredStore(inner, local_ttl=2.0)


@pytest.mark.parametrize("change", ["write", "remove", "replace", "sweep"])
async def test_what_is_read_while_a_change_is_on_its_way_is_not_remembered(change: str) -> None:
    # A change has been asked for and has not reached the store behind. Someone reads,
    # and is rightly given what is still there. Remembered, it would be given again
    # once the change had landed, to whoever asked before the answer came back.
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store)
    on_its_way = behind.before[change] = asyncio.Event()
    answered = behind.hold[change] = asyncio.Event()
    asked: Coroutine[object, object, object]
    if change == "write":
        asked = store.write(
            "c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user"
        )
    elif change == "remove":
        asked = store.remove("c:a", renew="t:user")
    elif change == "replace":
        asked = store.replace("t:user")
    else:
        asked = cast("SweepingStore", store).sweep("c:")
    changing = asyncio.ensure_future(asked)
    await asyncio.sleep(0)
    await same_as_behind(store, behind)  # still the old value, from the store behind
    on_its_way.set()
    await asyncio.sleep(0)  # landed, and not yet answered
    await same_as_behind(store, behind)
    answered.set()
    await changing
    await same_as_behind(store, behind)
    assert vars(store)["_pending"] == {}
    assert vars(store)["_sweeping"] == 0


async def test_a_name_with_two_changes_on_their_way_is_settled_when_both_are_answered() -> None:
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    first = behind.hold["replace"] = asyncio.Event()
    one = asyncio.ensure_future(store.replace("t:user"))
    await asyncio.sleep(0)
    second = behind.hold["replace"] = asyncio.Event()
    two = asyncio.ensure_future(store.replace("t:user"))
    await asyncio.sleep(0)
    del behind.hold["replace"]
    first.set()
    await one
    await kept(behind.inner)  # by another process, under the tokens as they are now
    assert (await store.read("c:a", T, now=1000.0))[0] is not None
    assert "c:a" not in vars(store)["_copies"]  # one change is still on its way
    second.set()
    await two
    assert (await store.read("c:a", T, now=1000.0))[0] is not None
    assert "c:a" in vars(store)["_copies"]  # and now it is remembered
    assert vars(store)["_pending"] == {}


@pytest.mark.parametrize("change", ["write", "remove", "replace", "sweep"])
async def test_a_read_begun_while_a_change_was_on_its_way_and_answered_after_is_not_believed(
    change: str,
) -> None:
    # It fetched what was there before the change landed, and its answer came back when
    # the change was over and nothing was on its way any more.
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(behind.inner)
    on_its_way = behind.before[change] = asyncio.Event()
    asked: Coroutine[object, object, object]
    if change == "write":
        asked = store.write(
            "c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user"
        )
    elif change == "remove":
        asked = store.remove("c:a", renew="t:user")
    elif change == "replace":
        asked = store.replace("t:user")
    else:
        asked = cast("SweepingStore", store).sweep("c:")
    changing = asyncio.ensure_future(asked)
    await asyncio.sleep(0)
    held = behind.hold["read"] = asyncio.Event()
    reading = asyncio.ensure_future(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)  # has the old value in hand
    del behind.hold["read"]
    on_its_way.set()
    await changing
    held.set()
    await reading
    await same_as_behind(store, behind)


@pytest.mark.parametrize("change", ["remove", "replace", "sweep"])
async def test_what_is_written_while_another_change_is_on_its_way_is_not_remembered(
    change: str,
) -> None:
    # A removal has been asked for and has not reached the store behind. A value is
    # written meanwhile, and kept, under tokens that still stand. Remembered, it would
    # be given out again once the removal had landed and before its answer was in.
    behind = Slow()
    store = TieredStore(behind, local_ttl=30.0)
    on_its_way = behind.before[change] = asyncio.Event()
    answered = behind.hold[change] = asyncio.Event()
    asked: Coroutine[object, object, object]
    if change == "remove":
        asked = store.remove("c:a")
    elif change == "replace":
        asked = store.replace("t:user")
    else:
        asked = cast("SweepingStore", store).sweep("c:")
    changing = asyncio.ensure_future(asked)
    await asyncio.sleep(0)
    await kept(store)  # written by this process, and kept by the store behind
    on_its_way.set()
    await asyncio.sleep(0)  # the other change has landed, and is not yet answered
    await same_as_behind(store, behind)
    answered.set()
    await changing
    await same_as_behind(store, behind)
