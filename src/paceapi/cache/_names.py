"""Where a cached value lives in a store, and the tokens that say whether it is still good.

The names are meant to be read by a person looking at the store, and to stay
the same from one version to the next: another process, or an older one, may
be reading what this one wrote.

    <prefix>:c:{<namespace>:-:<resource>}            a value with no entity
    <prefix>:c:{<namespace>:e=<entity>}:<resource>   a value of one entity
    <...>:<function>:<arguments>                     a cached function's, for some arguments
    <...>}:r=<release><...>                          any of those, kept for one release

    <prefix>:t                                       the cache's token
    <prefix>:t:<namespace>                           a namespace's
    <prefix>:t:{<namespace>:e=<entity>}              an entity's
    <prefix>:t:{<namespace>:e=<entity>}:<resource>   a resource's, of one entity
    <prefix>:t:{<namespace>:-:<resource>}            a resource's, of none

    <prefix>:l:<a value's name, from its tag on>:<tokens>   the lock a value is made under

The braces are a hash tag: on Redis Cluster a value, its entity's token and
its resource's token land in one slot, and can be read in one step.

Every part is escaped, so no part holds a ":" or an "=" of its own.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import final

from paceapi.stores._names import part


@final
@dataclass(frozen=True, slots=True)
class Place:
    """One cached value's place: what it is called, and what it is filed under.

    Attributes:
        namespace: The namespace's name, as it was given.
        entity: The entity within the namespace, or `None`.
        resource: The resource's name.
        key: The value's key in the store.
        lock: What the name of a lock it is made under starts with.
        tokens: The names of the tokens the value is written under, widest first.
    """

    namespace: str
    entity: str | None
    resource: str
    key: str
    lock: str
    tokens: tuple[str, ...]

    @property
    def about(self) -> tuple[str, str | None, str]:
        """The namespace, entity and resource, as an event names them."""
        return self.namespace, self.entity, self.resource


def cache_token(prefix: str) -> str:
    """The token that everything in a cache is written under."""
    return f"{prefix}:t"


def namespace_token(prefix: str, namespace: str) -> str:
    """The token that everything in a namespace is written under."""
    return f"{prefix}:t:{part(namespace)}"


def entity_token(prefix: str, namespace: str, entity: str) -> str:
    """The token that everything of one entity is written under."""
    return f"{prefix}:t:{{{part(namespace)}:e={part(entity)}}}"


def resource_token(prefix: str, namespace: str, entity: str | None, resource: str) -> str:
    """The token that one resource, of one entity or of none, is written under."""
    home, rest = _home(namespace, entity, resource)
    return f"{prefix}:t:{home}{rest}"


def place(  # noqa: PLR0913 - the parts of a name
    prefix: str,
    namespace: str,
    entity: str | None,
    resource: str,
    within: Sequence[str] = (),
    *,
    release: str | None = None,
) -> Place:
    """Work out where a value lives. `prefix` is already escaped.

    With a release, the value's key holds it: another release of the app
    works out other keys, and never reads this one's values. The tokens do
    not hold it, so an invalidation by any release reaches them all.

    A cached function's values live further down than a plain value of the
    same resource: under the function's own name, and then under what its
    arguments were written as. They are filed under the same tokens, so
    invalidating the resource covers every one of them, whichever function
    made them.
    """
    tokens = [cache_token(prefix), namespace_token(prefix, namespace)]
    if entity is not None:
        tokens.append(entity_token(prefix, namespace, entity))
    tokens.append(resource_token(prefix, namespace, entity, resource))
    name, rest = _home(namespace, entity, resource)
    if release is not None:
        name = f"{name}:r={part(release)}"  # an escaped part never holds "=", as with "e="
    name = f"{name}{rest}"
    for further in within:
        name = f"{name}:{part(further)}"
    return Place(
        namespace, entity, resource, f"{prefix}:c:{name}", f"{prefix}:l:{name}", tuple(tokens)
    )


def lock_name(where: Place, seen: Sequence[str]) -> str:
    """The name of the lock a value is made under by whoever saw these tokens.

    The tokens are part of it. Someone who asks after an invalidation has
    seen other tokens, and takes another lock than the one held by whoever
    is still making the value from before it: nobody waits for a value
    that is out of date already. And it is not among the values, where a
    purge would find it and count it as one.
    """
    told = hashlib.sha256("\n".join(seen).encode()).hexdigest()[:16]
    return f"{where.lock}:{told}"


def keys_under(prefix: str, namespace: str | None = None, entity: str | None = None) -> str:
    """What the key of every value in a cache, a namespace or an entity starts with.

    Each ends in a ":", which closes the last part, so the namespace `user`
    never answers for `users`.
    """
    if namespace is None:
        return f"{prefix}:c:"
    if entity is None:
        return f"{prefix}:c:{{{part(namespace)}:"
    return f"{prefix}:c:{{{part(namespace)}:e={part(entity)}}}:"


def of_another_release(key: str, release: str | None) -> bool:
    """Whether a value's key says it is kept for a release other than this one.

    A value kept for a release has `:r=<release>` straight after its hash
    tag. No part holds a "}" or an "=" of its own, so the first "}" closes
    the tag, and what follows it is never a resource that only looks like
    a release. A value kept for no release, as a persistent namespace's
    is, is no other release's. With no release to compare, every release
    is another one.
    """
    after = key.partition("}")[2]
    if not after.startswith(":r="):
        return False
    return release is None or after[3:].partition(":")[0] != part(release)


def _home(namespace: str, entity: str | None, resource: str) -> tuple[str, str]:
    """The hash tag a resource's names carry, and what follows it.

    Redis Cluster puts keys with one tag in one slot, and a script can only
    touch keys of one slot. So a value, its entity's token and its
    resource's token carry the same tag, and are read and written in one
    step. An entity's values share the entity's tag. A value that belongs
    to no entity has a tag of its own, with the resource in it: a namespace
    of a great many such values is then spread over the cluster, where one
    tag for the namespace would put them all on one node. No part can hold
    a brace of its own, or an "=" that would pass a resource off as an
    entity: escaping turns them into "%7B" and "%3D".
    """
    if entity is None:
        return f"{{{part(namespace)}:-:{part(resource)}}}", ""
    return f"{{{part(namespace)}:e={part(entity)}}}", f":{part(resource)}"
