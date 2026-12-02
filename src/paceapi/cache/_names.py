"""Where a cached value lives in a store, and the tokens that say whether it is still good.

The names are meant to be read by a person looking at the store, and to stay
the same from one version to the next: another process, or an older one, may
be reading what this one wrote.

    <prefix>:c:{<namespace>:-}:<resource>            a value with no entity
    <prefix>:c:{<namespace>:e=<entity>}:<resource>   a value of one entity
    <...>:<resource>:<function>:<arguments>          a cached function's, for some arguments
    <...>}:r=<release>:<resource>                    any of those, kept for one release

    <prefix>:t                                       the cache's token
    <prefix>:t:<namespace>                           a namespace's
    <prefix>:t:{<namespace>:e=<entity>}              an entity's
    <prefix>:t:{<namespace>:<slot>}:<resource>       a resource's

The braces are a hash tag: on Redis Cluster a value, its entity's token and
its resource's token land in one slot, and can be read in one step.

Every part is escaped, so no part holds a ":" or an "=" of its own.
"""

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
        tokens: The names of the tokens the value is written under, widest first.
    """

    namespace: str
    entity: str | None
    resource: str
    key: str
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
    return f"{prefix}:t:{_home(namespace, entity)}"


def resource_token(prefix: str, namespace: str, entity: str | None, resource: str) -> str:
    """The token that one resource, of one entity or of none, is written under."""
    return f"{prefix}:t:{_home(namespace, entity)}:{part(resource)}"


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
    key = f"{prefix}:c:{_home(namespace, entity)}"
    if release is not None:
        key = f"{key}:r={part(release)}"  # an escaped part never holds "=", as with "e="
    key = f"{key}:{part(resource)}"
    for further in within:
        key = f"{key}:{part(further)}"
    return Place(namespace, entity, resource, key, tuple(tokens))


def keys_under(prefix: str, namespace: str | None = None, entity: str | None = None) -> str:
    """What the key of every value in a cache, a namespace or an entity starts with.

    Each ends in a ":", which closes the last part, so the namespace `user`
    never answers for `users`.
    """
    if namespace is None:
        return f"{prefix}:c:"
    if entity is None:
        return f"{prefix}:c:{{{part(namespace)}:"
    return f"{prefix}:c:{_home(namespace, entity)}:"


def _home(namespace: str, entity: str | None) -> str:
    """A namespace and an entity, or none, as one hash tag.

    Redis Cluster puts keys with one tag in one slot, and a script can only
    touch keys of one slot. So a value, its entity's token and its
    resource's token carry the same tag, and are read and written in one
    step. No part can hold a brace of its own: escaping turns it into "%7B".
    """
    return f"{{{part(namespace)}:{_slot(entity)}}}"


def _slot(entity: str | None) -> str:
    # An escaped part never holds "=", so no entity can be taken for the
    # place of values that have none.
    return "-" if entity is None else f"e={part(entity)}"
