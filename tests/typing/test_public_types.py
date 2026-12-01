"""Static expectations about the public API, enforced by pyright and mypy."""

from typing import assert_type

import paceapi


def test_version_is_a_str() -> None:
    assert_type(paceapi.__version__, str)
