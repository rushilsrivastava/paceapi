"""Functions annotated with names that only the type checker has.

Only Python 3.14 and later can import this module. Before that an annotation
is read where its function is defined, and these names are not there to read.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from decimal import Decimal  # noqa: TC004 - not there when it runs, which is the point

    from starlette.requests import HTTPConnection  # noqa: TC004 - as above


async def priced(amount: Decimal, user_id: int) -> str:
    return f"{user_id}:{amount}"


def tenant(connection: HTTPConnection) -> str:
    return connection.headers.get("x-tenant", "nobody")
