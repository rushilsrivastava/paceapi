"""Keys defined under string annotations, some of which cannot be read where they are used.

`from __future__ import annotations` turns every annotation into a string, to be
read against this module. One that names what only the type checker imports
cannot be read at all: it says nothing of how its key is to be called.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Header

if TYPE_CHECKING:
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
