"""What every cache store must do, whatever it is built on.

Subclass :class:`CacheStoreContract` in a test module and provide a ``store``
fixture. The Redis store will reuse this unchanged.
"""

from typing import cast

import pytest

from paceapi.stores.caching import CacheStore, Entry, SelectiveSweepingStore, SweepingStore

TOKENS = ["t", "t:user", "t:user:42"]


class CacheStoreContract:
    pytestmark = pytest.mark.anyio

    async def forget(self, store: CacheStore, token: str) -> None:
        """Make the store drop a token, as it may at any time. Each store's tests say how."""
        raise NotImplementedError

    async def test_a_token_that_was_dropped_comes_back_with_a_value_it_never_had(
        self, store: CacheStore
    ) -> None:
        # A store that counted its tokens from one would hand the old value out again,
        # and everything written under it would look fresh.
        had: set[str] = set()
        for _ in range(5):
            await store.write("c:a", b"value", tokens=["t:kept"], seen=None, ttl=60.0, now=1000.0)
            entry, (current,) = await store.read("c:a", ["t:kept"], now=1000.0)
            assert entry is not None
            assert entry.tokens == (current,)
            had.add(current)
            await self.forget(store, "t:kept")
            entry, (after,) = await store.read("c:a", ["t:kept"], now=1000.0)
            assert after not in had
            assert entry is None or entry.tokens != (after,)

    async def test_a_write_changes_no_token(self, store: CacheStore) -> None:
        _, before = await store.read("c:a", TOKENS, now=1000.0)
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        await store.write("c:b", b"value", tokens=TOKENS, seen=before, ttl=60.0, now=1000.0)
        _, after = await store.read("c:a", TOKENS, now=1000.0)
        assert after == before

    async def test_a_time_to_live_is_kept_to_a_fraction_of_a_second(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=0.25, now=1000.0)
        entry, _ = await store.read("c:a", TOKENS, now=1000.2)
        assert entry is not None
        assert entry.expires_in == pytest.approx(0.05)
        entry, _ = await store.read("c:a", TOKENS, now=1000.25)
        assert entry is None

    async def test_a_time_to_live_below_nothing_removes_what_was_there(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        await store.write("c:a", b"other", tokens=TOKENS, seen=None, ttl=-1.0, now=1000.0)
        entry, _ = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is None

    async def test_nothing_written_reads_as_nothing(self, store: CacheStore) -> None:
        entry, tokens = await store.read("c:user:42:profile", TOKENS, now=1000.0)
        assert entry is None
        assert len(tokens) == 3

    async def test_a_token_is_made_when_it_is_first_asked_for_and_then_stays(
        self, store: CacheStore
    ) -> None:
        _, first = await store.read("c:a", TOKENS, now=1000.0)
        _, again = await store.read("c:b", TOKENS, now=1001.0)
        assert first == again
        assert all(first)
        assert len(set(first)) == 3  # each token has a value of its own

    async def test_a_value_is_read_back_with_the_tokens_it_was_written_under(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        entry, tokens = await store.read("c:a", TOKENS, now=1000.0)
        assert entry == Entry(b"value", tokens, 60.0)

    async def test_tokens_come_back_in_the_order_they_were_asked_for(
        self, store: CacheStore
    ) -> None:
        _, forwards = await store.read("c:a", TOKENS, now=1000.0)
        _, backwards = await store.read("c:a", TOKENS[::-1], now=1000.0)
        assert backwards == forwards[::-1]

    async def test_an_entry_is_there_until_its_time_to_live_and_gone_at_it(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        entry, _ = await store.read("c:a", TOKENS, now=1059.5)
        assert entry is not None
        assert entry.expires_in == pytest.approx(0.5)
        entry, _ = await store.read("c:a", TOKENS, now=1060.0)
        assert entry is None

    async def test_a_time_to_live_of_nothing_stores_nothing_and_removes_what_was_there(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        await store.write("c:a", b"other", tokens=TOKENS, seen=None, ttl=0.0, now=1000.0)
        entry, _ = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is None

    async def test_replacing_a_token_changes_that_one_and_no_other(self, store: CacheStore) -> None:
        _, before = await store.read("c:a", TOKENS, now=1000.0)
        await store.replace("t:user")
        _, after = await store.read("c:a", TOKENS, now=1000.0)
        assert (after[0], after[2]) == (before[0], before[2])
        assert after[1] != before[1]

    async def test_a_token_never_takes_a_value_it_has_had(self, store: CacheStore) -> None:
        seen: set[str] = set()
        for _ in range(50):
            _, (token,) = await store.read("c:a", ["t"], now=1000.0)
            assert token not in seen
            seen.add(token)
            await store.replace("t")

    async def test_replacing_a_token_nobody_has_asked_for_is_not_an_error(
        self, store: CacheStore
    ) -> None:
        await store.replace("t:never:asked")
        _, (token,) = await store.read("c:a", ["t:never:asked"], now=1000.0)
        assert token

    async def test_an_entry_keeps_the_tokens_it_was_written_under(self, store: CacheStore) -> None:
        # Which is how whoever reads it can tell that one of them has been replaced since.
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        _, before = await store.read("c:a", TOKENS, now=1000.0)
        await store.replace("t:user:42")
        entry, after = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is not None
        assert entry.tokens == before
        assert entry.tokens != after

    async def test_a_write_under_the_tokens_its_writer_saw_is_kept_while_they_stand(
        self, store: CacheStore
    ) -> None:
        _, saw = await store.read("c:a", TOKENS, now=1000.0)
        kept = await store.write("c:a", b"value", tokens=TOKENS, seen=saw, ttl=60.0, now=1001.0)
        assert kept is True
        entry, current = await store.read("c:a", TOKENS, now=1001.0)
        assert entry == Entry(b"value", saw, 60.0)
        assert current == saw

    async def test_a_write_under_tokens_that_have_changed_since_is_not_kept(
        self, store: CacheStore
    ) -> None:
        # A value worked out from what was read before an invalidation is out of date
        # already. Kept, it could never be read, and would be in the way of a newer one.
        _, saw = await store.read("c:a", TOKENS, now=1000.0)
        await store.replace("t:user")
        assert await store.write("c:a", b"new", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        kept = await store.write("c:a", b"stale", tokens=TOKENS, seen=saw, ttl=60.0, now=1001.0)
        assert kept is False
        entry, current = await store.read("c:a", TOKENS, now=1001.0)
        assert entry is not None
        assert (entry.value, entry.tokens) == (b"new", current)

    async def test_a_write_that_is_not_kept_leaves_nothing_where_there_was_nothing(
        self, store: CacheStore
    ) -> None:
        _, saw = await store.read("c:a", TOKENS, now=1000.0)
        await store.replace("t")
        assert not await store.write("c:a", b"stale", tokens=TOKENS, seen=saw, ttl=60.0, now=1000.0)
        entry, _ = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is None

    async def test_a_write_can_renew_one_of_its_tokens_first(self, store: CacheStore) -> None:
        # Which is how setting a value leaves stale whatever was being loaded in its place.
        _, before = await store.read("c:a", TOKENS, now=1000.0)
        kept = await store.write(
            "c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0, renew="t:user:42"
        )
        assert kept is True
        entry, after = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is not None
        assert entry.tokens == after  # written under the new one
        assert after[:2] == before[:2]
        assert after[2] != before[2]

    async def test_renewing_a_token_goes_with_a_write_under_the_tokens_as_they_are(
        self, store: CacheStore
    ) -> None:
        # Renewing first and then checking what was seen could never keep anything.
        _, saw = await store.read("c:a", TOKENS, now=1000.0)
        with pytest.raises(ValueError, match="renew"):
            await store.write(
                "c:a", b"value", tokens=TOKENS, seen=saw, ttl=60.0, now=1000.0, renew="t:user:42"
            )
        _, after = await store.read("c:a", TOKENS, now=1000.0)
        assert after == saw  # and nothing was renewed

    async def test_removing_can_renew_a_token_as_well(self, store: CacheStore) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        _, before = await store.read("c:a", TOKENS, now=1000.0)
        await store.remove("c:a", renew="t:user:42")
        entry, after = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is None
        assert after[:2] == before[:2]
        assert after[2] != before[2]
        await store.remove("c:never", renew="t:never")  # and neither need be there

    async def test_writing_again_replaces_the_value_its_tokens_and_its_life(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"first", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        await store.replace("t")
        await store.write("c:a", b"second", tokens=TOKENS, seen=None, ttl=10.0, now=1030.0)
        entry, tokens = await store.read("c:a", TOKENS, now=1030.0)
        assert entry == Entry(b"second", tokens, 10.0)

    async def test_an_entry_can_be_removed_and_removing_nothing_is_not_an_error(
        self, store: CacheStore
    ) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=1000.0)
        await store.remove("c:a")
        await store.remove("c:a")
        entry, _ = await store.read("c:a", TOKENS, now=1000.0)
        assert entry is None

    async def test_the_store_has_a_clock_of_its_own(self, store: CacheStore) -> None:
        await store.write("c:a", b"value", tokens=TOKENS, seen=None, ttl=60.0, now=None)
        entry, _ = await store.read("c:a", TOKENS, now=None)
        assert entry is not None
        assert 59.0 < entry.expires_in <= 60.0


class SweepingStoreContract:
    """What a cache store that can sweep values by prefix must do."""

    pytestmark = pytest.mark.anyio

    async def test_a_sweep_removes_every_entry_under_a_prefix_and_no_other(
        self, store: CacheStore
    ) -> None:
        sweeping = cast("SweepingStore", store)
        names = (
            "c:user:1:a",
            "c:user:1:b",
            "c:user:2:a",
            "c:users:1:a",
            "c:team:1:a",
            "x:c:user:1:a",  # which has the prefix in it, and does not start with it
        )
        for name in names:
            await store.write(name, b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
        assert await sweeping.sweep("c:user:") == 3
        assert await sweeping.sweep("c:user:") == 0
        left = [
            name for name in names if (await store.read(name, ["t"], now=1000.0))[0] is not None
        ]
        assert left == ["c:users:1:a", "c:team:1:a", "x:c:user:1:a"]


class SelectiveSweepingStoreContract:
    """What a cache store that can sweep some of the values under a prefix must do."""

    pytestmark = pytest.mark.anyio

    async def test_a_sweep_removes_what_is_picked_under_a_prefix_and_nothing_else(
        self, store: CacheStore
    ) -> None:
        picking = cast("SelectiveSweepingStore", store)
        names = ("c:user:1:a", "c:user:1:b", "c:user:2:a", "c:users:1:b", "x:c:user:1:b")
        for name in names:
            await store.write(name, b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
        asked: set[str] = set()

        def ends_in_b(key: str) -> bool:
            asked.add(key)
            return key.endswith(":b")

        assert await picking.sweep_if("c:user:", ends_in_b) == 1
        assert asked == {
            "c:user:1:a",
            "c:user:1:b",
            "c:user:2:a",
        }  # and no key that is not under it
        assert await picking.sweep_if("c:user:", ends_in_b) == 0
        left = [
            name for name in names if (await store.read(name, ["t"], now=1000.0))[0] is not None
        ]
        assert left == ["c:user:1:a", "c:user:2:a", "c:users:1:b", "x:c:user:1:b"]
        assert await picking.sweep_if("c:", lambda key: True) == 3
