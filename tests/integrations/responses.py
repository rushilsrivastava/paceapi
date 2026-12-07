"""What the tests of kept responses share: a cache to watch, and someone to sign in as."""

from collections.abc import Mapping, Sequence
from typing import Annotated, Protocol

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel

from paceapi import Cache
from paceapi.keys import Key
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.testing import FrozenClock

ADA = {"Authorization": "Bearer ada"}
GRACE = {"Authorization": "Bearer grace"}
STORED = "paceapi; fwd=miss; stored"
MADE = "paceapi; fwd=miss"
BYPASSED = "paceapi; fwd=bypass"
BY_HEADER = ("Authorization", "Cookie")
"""What a cache is told of, to keep each caller's responses apart by what they signed in with."""

FOR_A_CDN = {
    "CDN-Cache-Control": "max-age=600",
    "Cloudflare-CDN-Cache-Control": "max-age=600",
    "Surrogate-Control": "max-age=600",
    "X-Accel-Expires": "600",
}
"""Headers a CDN or a proxy goes by in place of `Cache-Control`, and so of its `private`."""


class Answered(Protocol):
    """A response, as far as its headers go: whichever client it came back through."""

    @property
    def headers(self) -> Mapping[str, str]: ...


def said(response: Answered, name: str = "cache-control") -> list[str]:
    """What one of a response's headers says, a piece at a time and in lower case."""
    value = response.headers.get(name, "")
    return [piece.strip().lower() for piece in value.split(",") if piece.strip()]


class User(BaseModel):
    id: int
    name: str


class Profile(BaseModel):
    id: int
    bio: str = "first"


def current_user(authorization: Annotated[str | None, Header()] = None) -> User:
    known = {"Bearer ada": User(id=1, name="Ada"), "Bearer grace": User(id=2, name="Grace")}
    if authorization not in known:
        raise HTTPException(401, "Not signed in")
    return known[authorization]


CurrentUser = Annotated[User, Depends(current_user)]


def user_id(user: User) -> int:
    """Whose response it is: a scope, as a function of an endpoint's arguments."""
    return user.id


def user_name(user: User) -> str:
    """A part of a key, as a function of an endpoint's arguments."""
    return user.name


class Watching:
    """An observer that keeps what it is told."""

    def __init__(self) -> None:
        self.told: list[str] = []
        self.events: list[CacheEvent] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.told.append(event.outcome)
        self.events.append(event)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


class Kept:
    """A cache with a clock to move and an observer to ask, and a count of what endpoints did."""

    def __init__(
        self, credentials: Sequence[str] | None = None, *, caller: Key | None = None
    ) -> None:
        self.clock = FrozenClock()
        self.watching = Watching()
        self.cache = Cache(
            clock=self.clock,
            ttl=60,
            observers=[self.watching],
            credentials=credentials,
            caller=caller,
        )
        self.users = self.cache.namespace("user")
        self.pages = self.cache.namespace("page")
        self.calls = 0

    def called(self) -> int:
        """Count one more call of an endpoint, and say how many that makes."""
        self.calls += 1
        return self.calls
