"""Keys defined under string annotations, some of which cannot be read where they are used.

`from __future__ import annotations` turns every annotation into a string, to be
read against this module. One that names what only the type checker imports
cannot be read at all: it says nothing of how its key is to be called.
"""

from __future__ import annotations

import contextlib
import functools
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Header
from starlette.requests import HTTPConnection as Connection  # noqa: TC002 - read when it runs

if TYPE_CHECKING:
    from collections.abc import Generator

    from starlette.requests import Request

    from tests.integrations.responses import User

USERS = {"Bearer ada-laptop": 1, "Bearer ada-phone": 1, "Bearer grace": 2}


def user_id(authorization: Annotated[str | None, Header()] = None) -> int | None:
    return USERS.get(authorization or "")


def read(found: Annotated[int | None, Depends(user_id)]) -> str | None:
    """A key for FastAPI to resolve, every name of whose annotations is there to read."""
    return None if found is None else str(found)


def unread(found: Annotated[User | int | None, Depends(user_id)]) -> str | None:
    """A key for FastAPI to resolve, whose annotation names what only the type checker has.

    Called with a request instead, it would return the request as text.
    """
    return None if found is None else str(found)


def unread_request(request: Request) -> str | None:
    """A key to call with the request, which only the type checker knows is one."""
    return request.headers.get("x-user")


def quoted(connection: "Connection") -> str | None:  # noqa: UP037 - text twice over, on purpose
    """A key to call with the connection, quoted where every annotation is text already."""
    return connection.headers.get("x-user")


def quoted_beside_what_cannot_be_read(
    connection: "Connection",  # noqa: UP037 - as above
) -> User | str | None:
    """The same, where what it returns is annotated with what only the type checker has."""
    return connection.headers.get("x-user")


def quoted_for_fastapi(
    found: "int | None" = Depends(user_id),  # noqa: B008, UP037 - as above, for FastAPI
) -> str | None:
    """A key for FastAPI to resolve, annotated in the same way."""
    return None if found is None else str(found)


def unread_after_the_request(
    request: Request, found: Annotated[User | int | None, Depends(user_id)] = None
) -> str | None:
    """A key for FastAPI to resolve, which asks for the request as well.

    Called with the request alone, it would give every caller the same name.
    """
    return None if found is None else str(found)


class ByHeader:
    """A key that is an object. What it returns is all of its annotations that cannot be read."""

    def __call__(self, connection: Connection) -> User | str | None:
        return connection.headers.get("x-user")


@contextlib.contextmanager
def watched() -> Generator[None]:
    yield


class ByHeaderWatched:
    """The same, with its `__call__` inside a decorator that another module defines.

    A context manager used as a decorator puts what it decorates inside a function of
    `contextlib`'s own, which has that module's names and not this one's.
    """

    @watched()
    def __call__(self, connection: Connection) -> User | str | None:
        return connection.headers.get("x-user")


def named_by(header: str, connection: Connection) -> User | str | None:
    return connection.headers.get(header)


by_header = ByHeader()
"""A key to call with the connection, which is there to read under the name it has here."""

by_header_watched = ByHeaderWatched()
"""The same, whose annotations are read where it was written and not where it was wrapped."""

by_a_header_given_before = functools.partial(named_by, "x-user")
"""The same, as a function with its first argument filled in."""
