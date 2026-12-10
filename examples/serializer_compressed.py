"""A serializer of your own: what the JSON serializer keeps, compressed."""

import zlib

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache
from paceapi.cache.serializers import JSONSerializer


class Report(BaseModel):
    month: str
    lines: list[str]


LOADS: list[str] = []  # a note of each report that had to be made


async def build(month: str) -> Report:
    """A stand-in for a report that is slow to make and long to read."""
    LOADS.append(month)
    return Report(month=month, lines=[f"line {n}: nothing to report" for n in range(500)])


# --8<-- [start:serializer]
class Compressed:
    """JSON serialization with zlib compression."""

    def __init__(self) -> None:
        self._json = JSONSerializer()

    @property
    def name(self) -> str:
        # Stored with every entry; entries written under another name are misses
        # and are never passed to `loads`.
        return "json+zlib"

    def fingerprint(self, kind: type[object] | None) -> str:
        # Delegate to JSONSerializer, which also detects model schema changes.
        return self._json.fingerprint(kind)

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return zlib.compress(self._json.dumps(value, kind))

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        try:
            plain = zlib.decompress(data)
        except zlib.error as error:
            # ValueError is treated as an ordinary miss; any other exception is a
            # miss that is also logged as a warning.
            msg = "not compressed JSON"
            raise ValueError(msg) from error
        return self._json.loads(plain, kind)


# --8<-- [end:serializer]


def create_app(cache: Cache) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:namespace]
    # Per-namespace serializer; `Cache(serializer=Compressed())` sets the default.
    reports = cache.namespace("report", ttl=3600, serializer=Compressed())

    @app.get("/reports/{month}")
    async def report(month: str) -> Report:
        return await reports.get_or_set(month, lambda: build(month), type=Report)

    # --8<-- [end:namespace]
    return app


cache = Cache()
app = create_app(cache)
