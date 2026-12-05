"""A MongoDB store reads its own documents the same way, however its client decodes BSON."""

from collections.abc import Mapping
from datetime import timedelta, timezone

import pytest
from bson.codec_options import CodecOptions, DatetimeConversion, TypeDecoder, TypeRegistry
from bson.raw_bson import RawBSONDocument
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from paceapi.stores.mongodb import MongoStore
from tests.stores.test_mongodb_indexes import use_every_call

pytestmark = pytest.mark.anyio


async def test_a_store_works_on_a_client_that_decodes_dates_as_datetime_ms(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    address = await mongo_db.client.address
    assert address is not None
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(
        *address,
        serverSelectionTimeoutMS=2000,
        directConnection=True,
        datetime_conversion=DatetimeConversion.DATETIME_MS,
    )
    try:
        await use_every_call(MongoStore(client[mongo_db.name]), prefix)
    finally:
        await client.close()


_AS_DATETIME_MS: CodecOptions[dict[str, object]] = CodecOptions(
    tz_aware=True, datetime_conversion=DatetimeConversion.DATETIME_MS
)
_IN_ANOTHER_ZONE: CodecOptions[dict[str, object]] = CodecOptions(
    tz_aware=True, tzinfo=timezone(timedelta(hours=-8))
)
_AS_RAW_BSON: CodecOptions[RawBSONDocument] = CodecOptions(document_class=RawBSONDocument)


class _FloatsAsText(TypeDecoder):
    """Decodes every BSON double as a string, as an app's own type registry may."""

    @property
    def bson_type(self) -> type[float]:
        return float

    def transform_bson(self, value: float) -> str:
        return str(value)


_WITH_OWN_TYPES: CodecOptions[dict[str, object]] = CodecOptions(
    type_registry=TypeRegistry([_FloatsAsText()])
)


@pytest.mark.parametrize(
    "decoding",
    [
        pytest.param(_AS_DATETIME_MS, id="dates as DatetimeMS"),
        pytest.param(_IN_ANOTHER_ZONE, id="dates in another time zone"),
        pytest.param(_AS_RAW_BSON, id="documents as raw BSON"),
        pytest.param(_WITH_OWN_TYPES, id="numbers decoded by a type registry"),
    ],
)
async def test_a_store_works_on_a_database_handle_with_codec_options_of_its_own(
    mongo_db: AsyncDatabase[dict[str, object]],
    prefix: str,
    decoding: CodecOptions[Mapping[str, object]],
) -> None:
    await use_every_call(MongoStore(mongo_db.with_options(codec_options=decoding)), prefix)
