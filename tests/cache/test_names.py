"""Where a cached value and its tokens live, and the slot they share on a cluster."""

from hypothesis import given
from hypothesis import strategies as st

from paceapi.cache._names import keys_under, place
from paceapi.stores._names import part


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
