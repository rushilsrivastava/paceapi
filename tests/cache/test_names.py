"""Where a cached value and its tokens live, and the slot they share on a cluster."""

import hashlib
from urllib.parse import quote

from hypothesis import given
from hypothesis import strategies as st

from paceapi.cache._names import keys_under, lock_name, place
from paceapi.stores._names import LONGEST_PART, part


def tag(name: str) -> str | None:
    """What Redis Cluster picks a key's slot by: what lies between its first braces."""
    start = name.find("{")
    end = name.find("}", start + 1)
    if start == -1 or end in {-1, start + 1}:
        return None
    return name[start + 1 : end]


def test_a_value_shares_a_tag_with_the_tokens_of_its_entity_and_its_resource() -> None:
    where = place("pace", "user", "42", "profile", ("load", "page-2"))
    assert where.key == "pace:c:{user:e=42}:profile:load:page-2"
    assert where.tokens == (
        "pace:t",
        "pace:t:user",
        "pace:t:{user:e=42}",
        "pace:t:{user:e=42}:profile",
    )
    assert tag(where.key) == tag(where.tokens[2]) == tag(where.tokens[3]) == "user:e=42"
    # The cache's token and the namespace's are everyone's, and live where they fall.
    assert tag(where.tokens[0]) is None
    assert tag(where.tokens[1]) is None


def test_a_value_that_belongs_to_no_entity_shares_a_tag_with_its_resources_token() -> None:
    where = place("pace", "user", None, "defaults", ("load", "page-2"))
    assert where.key == "pace:c:{user:-:defaults}:load:page-2"
    assert where.tokens == ("pace:t", "pace:t:user", "pace:t:{user:-:defaults}")
    assert tag(where.key) == tag(where.tokens[2]) == "user:-:defaults"


def test_the_values_of_a_namespace_with_no_entities_do_not_all_share_a_slot() -> None:
    # A namespace such as `product`, with a value for each of a great many names. Under
    # one tag they would all be on one node of a cluster.
    tags = {tag(place("pace", "product", None, f"sku-{number}").key) for number in range(100)}
    assert len(tags) == 100


def test_a_release_comes_after_the_tag_and_before_anything_else() -> None:
    assert place("pace", "user", "42", "profile", ("load",), release="9c2e").key == (
        "pace:c:{user:e=42}:r=9c2e:profile:load"
    )
    assert place("pace", "user", None, "defaults", ("load",), release="9c2e").key == (
        "pace:c:{user:-:defaults}:r=9c2e:load"
    )
    # A release is escaped like any other part, and so is a part that looks like one.
    assert place("pace", "user", "42", "profile", release="a:b {c}").key == (
        "pace:c:{user:e=42}:r=a%3Ab%20%7Bc%7D:profile"
    )
    assert place("pace", "user", "42", "r=9c2e").key == "pace:c:{user:e=42}:r%3D9c2e"


names = st.text(min_size=1, max_size=20)


@given(names, names, names, names, names)
def test_no_name_can_open_a_tag_of_its_own(
    prefix: str, namespace: str, entity: str, resource: str, further: str
) -> None:
    where = place(part(prefix), namespace, entity, resource, (further,))
    expected = f"{part(namespace)}:e={part(entity)}"
    assert tag(where.key) == tag(where.tokens[2]) == tag(where.tokens[3]) == expected
    alone = place(part(prefix), namespace, None, resource, (further,))
    assert tag(alone.key) == tag(alone.tokens[2]) == f"{part(namespace)}:-:{part(resource)}"
    for name in (where.key, *where.tokens, alone.key, *alone.tokens):
        assert name.count("{") == name.count("}") <= 1


def test_what_a_sweep_looks_for_ends_where_a_name_ends() -> None:
    assert keys_under("pace") == "pace:c:"
    assert keys_under("pace", "user") == "pace:c:{user:"
    assert keys_under("pace", "user", "42") == "pace:c:{user:e=42}:"
    assert not place("pace", "users", None, "x").key.startswith(keys_under("pace", "user"))
    assert not place("pace", "user", "421", "x").key.startswith(keys_under("pace", "user", "42"))
    assert not place("pace2", "user", "42", "x").key.startswith(keys_under("pace"))
    assert place("pace", "user", "42", "x").key.startswith(keys_under("pace", "user", "42"))
    assert place("pace", "user", "42", "x").key.startswith(keys_under("pace", "user"))
    assert place("pace", "user", None, "x").key.startswith(keys_under("pace", "user"))


def test_a_lock_is_named_after_its_value_and_the_tokens_it_was_looked_for_under() -> None:
    where = place("pace", "user", "1", "profile", ("app.load", "i1-7"), release="v2")
    assert where.key == "pace:c:{user:e=1}:r=v2:profile:app.load:i1-7"
    before, after = lock_name(where, ("a", "b", "c", "d")), lock_name(where, ("a", "b", "c", "e"))
    assert before.startswith("pace:l:{user:e=1}:r=v2:profile:app.load:i1-7:")
    assert tag(before) == tag(where.key)
    assert len(before.rsplit(":", 1)[1]) == 16
    assert before == lock_name(where, ["a", "b", "c", "d"])  # the same for whoever saw the same
    # Whoever asks after an invalidation takes another lock than whoever asked before it.
    assert before != after
    assert lock_name(where, ("ab", "c")) != lock_name(where, ("a", "bc"))


def test_a_lock_is_not_among_the_values_a_purge_removes() -> None:
    where = place("pace", "user", "1", "profile")
    lock = lock_name(where, ("a",))
    for under in (keys_under("pace"), keys_under("pace", "user"), keys_under("pace", "user", "1")):
        assert where.key.startswith(under)
        assert not lock.startswith(under)


def as_first_written(text: str) -> str:
    """One part of a name as it was first worked out, before anything was remembered."""
    encoded = quote(text, safe="", errors="surrogatepass")
    if len(encoded) > LONGEST_PART:
        return "#" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return encoded


@given(st.text(max_size=200))
def test_a_part_is_what_it_always_was_however_it_is_worked_out(text: str) -> None:
    assert part(text) == as_first_written(text)
    assert part(text) == as_first_written(text)  # and the same when it is asked for again


def test_two_long_parts_that_are_no_text_do_not_share_a_digest() -> None:
    # Halves of a pair cannot be written as UTF-8. Each is still told from the other.
    high, low = "\ud800" * (LONGEST_PART + 1), "\udfff" * (LONGEST_PART + 1)
    assert part(high) == as_first_written(high)
    assert part(high) != part(low)


def test_a_part_is_kept_whole_up_to_the_longest_and_is_a_digest_beyond_it() -> None:
    assert part("a" * LONGEST_PART) == "a" * LONGEST_PART
    assert part("a" * (LONGEST_PART + 1)) == as_first_written("a" * (LONGEST_PART + 1))
    assert part("a" * (LONGEST_PART + 1)).startswith("#")
    # Short as it is written, and long once it is encoded: three characters for each.
    colons = ":" * (LONGEST_PART // 3 + 1)
    assert part(colons).startswith("#")
    assert part(":" * (LONGEST_PART // 3)) == "%3A" * (LONGEST_PART // 3)
    assert part("\ud800") == as_first_written("\ud800")  # half of a pair, which is no text
