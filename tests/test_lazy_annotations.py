"""Annotations that are read when they are asked for, as they are since Python 3.14."""

import importlib
import sys
from decimal import Decimal

import pytest

from paceapi import Cache
from paceapi._signatures import evaluated
from paceapi.keys import takes_connection

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 14),
    reason="before Python 3.14 a function cannot be annotated with a name that is not there",
)


def test_an_annotation_only_the_type_checker_has_is_left_as_its_text() -> None:
    # Read when it is asked for, it fails here, and not where the function was defined.
    priced = importlib.import_module("tests.annotated_lazily").priced
    signature = evaluated(priced)
    assert signature.parameters["amount"].annotation == "Decimal"
    assert signature.parameters["user_id"].annotation is int
    assert signature.return_annotation is str


@pytest.mark.anyio
async def test_a_function_annotated_so_can_be_cached() -> None:
    priced = importlib.import_module("tests.annotated_lazily").priced
    users = Cache(ttl=60).namespace("user")
    kept = users.cached("price", entity="user_id")(priced)
    assert await kept(Decimal(3), user_id=1) == "1:3"


def test_a_key_annotated_so_is_gone_by_the_name_it_was_annotated_with() -> None:
    # As for an annotation written as text that cannot be read: it names the connection.
    tenant = importlib.import_module("tests.annotated_lazily").tenant
    assert takes_connection(tenant)
