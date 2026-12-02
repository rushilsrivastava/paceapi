"""What two pure functions remember between calls, and that it has an end.

A part of a name and an address are worked out from text a caller sends, and
are remembered for the next request that sends the same. So what is kept is
bounded twice: in how long a text may be, and in how many there are.
"""

import importlib

from paceapi._addresses import read_address
from paceapi.stores._names import LONGEST_PART, part

MOST_PARTS = 4096
MOST_ADDRESSES = 1024


def remembered(module: str, function: str) -> tuple[int, int, int]:
    """How often a function gave what it remembered, how often not, and how much it holds."""
    told = getattr(importlib.import_module(module), function).cache_info()
    return told.hits, told.misses, told.currsize


def parts() -> tuple[int, int, int]:
    return remembered("paceapi.stores._names", "_short")


def addresses() -> tuple[int, int, int]:
    return remembered("paceapi._addresses", "_remembered")


def test_a_part_too_long_to_be_kept_whole_is_not_remembered() -> None:
    # A caller writes its own key. A long one is a digest every time, and is not kept.
    long = "a" * (LONGEST_PART + 1)
    before = parts()
    assert part(long) == part(long)
    assert parts() == before


def test_no_more_than_so_many_parts_are_remembered() -> None:
    for caller in range(MOST_PARTS + 500):
        part(f"caller:{caller}")
    assert parts()[2] == MOST_PARTS


def test_a_text_too_long_to_be_an_address_is_not_remembered() -> None:
    padded = " " * 70 + "198.51.100.9"
    before = addresses()
    assert str(read_address(padded)) == str(read_address(padded)) == "198.51.100.9"
    assert addresses() == before


def test_no_more_than_so_many_addresses_are_remembered() -> None:
    for caller in range(MOST_ADDRESSES + 500):
        read_address(f"no address {caller}")
    assert addresses()[2] == MOST_ADDRESSES
