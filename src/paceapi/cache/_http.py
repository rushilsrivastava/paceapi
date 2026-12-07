"""What HTTP says about caching, as far as a kept response needs it.

What a request asks of a cache (RFC 9111, 5.2.1), the validators that let
a client keep what it has (RFC 9110, 8.8.3 and 13.1.2), and the headers
that tell a client and the caches on the way what they may do and what
was done (RFC 9111, 5.2.2; RFC 9110, 12.5.5; RFC 9211; RFC 9213).
"""

import hashlib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final, Literal, final

_TAG: Final = re.compile(r'\s*(?:W/)?("[^"]*")\s*(?:,|$)')
"""One entity tag in a list of them, weak or not, and what ends it."""

_NAME: Final = "paceapi"
"""What this cache calls itself in `Cache-Status`."""

_IN_ITS_PLACE: Final = frozenset({"surrogate-control", "x-accel-expires"})
"""Response headers a CDN or a proxy goes by in place of `Cache-Control`, beside the
targeted ones."""

type Come = Literal["hit", "miss", "request", "bypass"]
"""How a response was come by: kept; made; made because the request asked; or
made with the cache left out."""


@final
@dataclass(frozen=True, slots=True)
class Asked:
    """What a request asks of a cache.

    Attributes:
        anew: Not to be answered with what is kept.
        unkept: That nothing of the answer be kept.
    """

    anew: bool
    unkept: bool


def asked(cache_control: Sequence[str], pragma: Sequence[str] = ()) -> Asked:
    """Read what a request asks of a cache.

    `no-store` asks for an answer that is made for it and not kept.
    `no-cache` asks for one that is made for it, and so does `max-age=0`,
    which is what a browser sends when a page is reloaded. A `max-age`
    that is not a number is taken for one of nought. `Pragma: no-cache`
    counts only where there is no `Cache-Control` at all. Nothing a
    client can send is an error.

    Args:
        cache_control: The request's `Cache-Control` lines.
        pragma: Its `Pragma` lines.
    """
    said = directives(cache_control or pragma)
    if not cache_control:
        return Asked(anew="no-cache" in said, unkept=False)
    unkept = "no-store" in said
    age = said.get("max-age", "1")
    at_once = age is None or not age.isascii() or not age.isdigit() or not age.strip("0")
    return Asked(anew=unkept or "no-cache" in said or at_once, unkept=unkept)


def etag(data: bytes, *, weak: bool) -> str:
    """Make an entity tag for some bytes.

    Args:
        data: What the tag stands for.
        weak: Whether the bytes sent may differ from these while meaning
            the same, as when a value is serialised again for each response.
    """
    tag = f'"{hashlib.sha256(data).hexdigest()[:32]}"'
    return f"W/{tag}" if weak else tag


def not_modified(if_none_match: Sequence[str], current: str) -> bool:
    """Whether a client that sent `If-None-Match` already has what would be sent.

    Tags are compared weakly, as the header requires: `W/"a"` and `"a"`
    are the same. `*` is whatever there is.

    Args:
        if_none_match: The request's `If-None-Match` lines.
        current: The entity tag of what would be sent.
    """
    opaque = current.removeprefix("W/")
    return any(line.strip() == "*" or opaque in _tags(line) for line in if_none_match)


def cache_control(*, private: bool, client_ttl: float | None) -> str | None:
    """Write the `Cache-Control` of a response, or `None` if there is nothing to say.

    Args:
        private: Whether the response is for one user, and not to be kept
            by a cache that serves several.
        client_ttl: How many seconds whoever receives it may keep it.
    """
    said = ["private"] if private else []
    if client_ttl is not None:
        said.append(f"max-age={int(client_ttl)}")
    return ", ".join(said) or None


def vary(existing: str | None, declared: Sequence[str]) -> str | None:
    """Add the request headers a response depends on to its `Vary`.

    Args:
        existing: The `Vary` the response has, if it has one.
        declared: The names of the headers to add.

    Returns:
        The new value, or `None` if it names nothing.
    """
    names = [name.strip() for name in (existing or "").split(",") if name.strip()]
    if "*" in names:
        return "*"
    have = {name.lower() for name in names}
    for name in declared:
        if name.lower() not in have:
            names.append(name)
            have.add(name.lower())
    return ", ".join(names) or None


def cache_status(
    come: Come, *, stored: bool = False, ttl: float = 0.0, before: str | None = None
) -> str:
    """Write `Cache-Status`: how this cache came by a response.

    Args:
        come: How.
        stored: Whether a response that was made has been kept.
        ttl: For a kept response, how many seconds it has left.
        before: The `Cache-Status` the response has already, from the
            caches it passed on its way here. This one is added after them.
    """
    if come == "hit":
        said = f"{_NAME}; hit; ttl={max(0, int(ttl))}"
    else:
        said = f"{_NAME}; fwd={come}" + ("; stored" if stored else "")
    return said if before is None else f"{before}, {said}"


def is_private(lines: Sequence[str]) -> bool:
    """Whether `Cache-Control` lines say that the whole response is for one user.

    `private` with a value, as in `private="Set-Cookie"`, says so of those
    headers alone: a cache that many share may keep the rest.
    """
    found = directives(lines)
    return "private" in found and found["private"] is None


def for_one_caller(lines: Sequence[str]) -> str:
    """Write `Cache-Control` lines so that they say the response is for one caller.

    `private` is added, unless they say so of the whole response already,
    and `public` is taken out: said together, the two leave it to a cache
    that many share which one it goes by.
    """
    stand = [
        member for member in members(lines) if member.partition("=")[0].strip().lower() != "public"
    ]
    if not is_private(lines):
        stand.append("private")
    return ", ".join(stand)


def in_place_of_cache_control(name: str) -> bool:
    """Whether a response header, named in lower case, is gone by in place of `Cache-Control`.

    `CDN-Cache-Control` and the other targeted headers (RFC 9213), which
    are named `...-Cache-Control` by convention; `Surrogate-Control`; and
    `X-Accel-Expires`, which nginx reads. A cache that goes by one of them
    does not read `Cache-Control`, and so not the `private` in it.
    """
    return name.endswith("-cache-control") or name in _IN_ITS_PLACE


def directives(lines: Sequence[str]) -> dict[str, str | None]:
    """Read `Cache-Control` lines: directives by name, without case, each with a value or none."""
    found: dict[str, str | None] = {}
    for line in lines:
        for member in _members(line):
            name, has_value, value = member.partition("=")
            if name.strip():
                found.setdefault(name.strip().lower(), _unquoted(value) if has_value else None)
    return found


def members(lines: Sequence[str]) -> list[str]:
    """The directives of `Cache-Control` lines, each as it was written."""
    return [member.strip() for line in lines for member in _members(line) if member.strip()]


def _members(line: str) -> Iterator[str]:
    """Split a list at its commas, but not at one inside a quoted string."""
    start, quoted, escaped = 0, False, False
    for at, char in enumerate(line):
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            yield line[start:at]
            start = at + 1
    yield line[start:]


def _unquoted(value: str) -> str:
    """A directive's value, out of its quotes if it is in any."""
    value = value.strip()
    if len(value) > 1 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def _tags(line: str) -> Iterator[str]:
    """The entity tags in a list, without their weakness, up to the first thing that is not one."""
    at = 0
    while found := _TAG.match(line, at):
        yield found.group(1)
        at = found.end()
