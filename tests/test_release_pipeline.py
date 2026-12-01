"""Guards on the release pipeline's configuration.

A release cannot be rehearsed in a unit test, and a version published to PyPI
can never be reused. These tests pin the settings that a real release depends
on, so that changing one of them is a deliberate act.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW = (ROOT / ".github" / "workflows" / "release.yml").read_text()


def test_first_release_is_pre_1_0() -> None:
    # With no earlier tag, release-please proposes 1.0.0 unless told otherwise.
    config = json.loads((ROOT / "release-please-config.json").read_text())
    assert config["packages"]["."]["initial-version"] == "0.1.0"


def test_release_build_checks_out_the_release_tag() -> None:
    # Building whatever commit triggered the run could publish code that is
    # newer than the release that was just tagged.
    assert "ref: ${{ needs.release-please.outputs.tag_name }}" in RELEASE_WORKFLOW


def test_release_pr_can_be_opened_with_a_token_that_triggers_ci() -> None:
    # Pull requests opened with the default token do not start CI, so the
    # release PR could never satisfy a required check.
    assert "token: ${{ secrets.RELEASE_PLEASE_TOKEN || github.token }}" in RELEASE_WORKFLOW
