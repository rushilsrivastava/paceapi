"""The documentation and the README only show code that a test runs."""

import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
PYTHON_BLOCK = re.compile(r"```(?:python|py)\b[^\n]*\n(.*?)```", re.DOTALL)
INCLUDE = re.compile(r'--8<-- "((?:examples|tests)/[^":]+)(?::([\w-]+))?"')


def python_blocks(page: Path) -> list[str]:
    return [str(block) for block in PYTHON_BLOCK.findall(page.read_text())]


def readme_app(index: int) -> FastAPI:
    """Execute one of the README's Python examples and return its FastAPI app."""
    namespace: dict[str, object] = {"__name__": "readme"}
    block = python_blocks(ROOT / "README.md")[index]
    exec(compile(block, "README.md", "exec"), namespace)  # noqa: S102 - the README is ours
    app = namespace["app"]
    assert isinstance(app, FastAPI)
    return app


def test_docs_pages_only_show_code_that_a_test_runs() -> None:
    # A Python block in the docs may hold nothing but includes from examples/ or tests/.
    shown = 0
    offenders: list[str] = []
    for page in sorted(DOCS.rglob("*.md")):
        for block in python_blocks(page):
            shown += 1
            lines = [line.strip() for line in block.splitlines() if line.strip()]
            if not lines or not all(INCLUDE.fullmatch(line) for line in lines):
                offenders.append(str(page.relative_to(ROOT)))
    assert offenders == []
    assert shown >= 10  # the guide exists and this test is looking at it


def test_every_include_points_at_a_marked_section() -> None:
    # The docs build does not complain about a section that is not there; it shows nothing.
    missing: list[str] = []
    for page in sorted(DOCS.rglob("*.md")):
        for path, section in INCLUDE.findall(page.read_text()):
            source = ROOT / path
            text = source.read_text() if source.is_file() else ""
            markers = (f"--8<-- [start:{section}]", f"--8<-- [end:{section}]")
            if not text or (section and not all(marker in text for marker in markers)):
                missing.append(f"{page.relative_to(ROOT)} -> {path}:{section}")
    assert missing == []


def test_the_readme_quickstart_is_the_tested_example() -> None:
    quickstart = python_blocks(ROOT / "README.md")[0]
    assert quickstart == (ROOT / "examples" / "quickstart.py").read_text()


def test_the_readme_quickstart_limits_requests() -> None:
    with TestClient(readme_app(0)) as client:
        replies = [client.get("/search") for _ in range(6)]
    assert [reply.status_code for reply in replies] == [200] * 5 + [429]
    assert replies[0].headers["x-ratelimit-remaining"] == "4"
    assert int(replies[-1].headers["retry-after"]) >= 1


def test_the_readme_user_example_counts_each_user_separately() -> None:
    assert len(python_blocks(ROOT / "README.md")) == 4
    with TestClient(readme_app(1)) as client:
        alice, bob = {"authorization": "Bearer alice"}, {"authorization": "Bearer bob"}
        left = [
            client.get("/me/reports", headers=who).headers["x-ratelimit-remaining"]
            for who in (alice, alice, bob)
        ]
        assert left == ["99", "98", "99"]
        assert client.get("/me/reports").status_code == 401


def test_the_readme_cache_example_caches_and_invalidates() -> None:
    with TestClient(readme_app(2)) as client:
        first = client.get("/users/1")
        assert first.json() == {"name": "Ada"}
        assert first.headers["cache-status"] == "paceapi; fwd=miss; stored"
        assert first.headers["cache-control"] == "max-age=0"

        second = client.get("/users/1")
        assert second.json() == {"name": "Ada"}
        assert second.headers["cache-status"].startswith("paceapi; hit")
        assert second.headers["cache-control"] == "max-age=0"

        updated = client.put("/users/1", json={"name": "Countess"})
        assert updated.status_code == 200
        assert updated.json() == {"name": "Countess"}

        refreshed = client.get("/users/1", headers={"If-None-Match": second.headers["etag"]})
        assert refreshed.status_code == 200
        assert refreshed.json() == {"name": "Countess"}
        assert refreshed.headers["cache-status"] == "paceapi; fwd=miss; stored"


def test_the_readme_traffic_example_serves_health_and_reports() -> None:
    with TestClient(readme_app(3)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/reports/2026-12").json() == {"month": "2026-12"}


def test_the_readme_links_nowhere_relative() -> None:
    # PyPI shows the README too, and a relative link is broken there.
    targets = re.findall(r"\]\(([^)]+)\)", (ROOT / "README.md").read_text())
    assert targets
    assert [target for target in targets if not target.startswith("https://")] == []


SITE = "https://rushilsrivastava.github.io/paceapi/"


def address_of(page: str) -> str:
    """Where a page of the docs is published."""
    if page == "index.md":
        return SITE
    return SITE + page.removesuffix("index.md").removesuffix(".md").rstrip("/") + "/"


def test_llms_txt_lists_every_page_in_the_nav_and_says_what_each_is_for() -> None:
    # A page in the nav is `Title: path.md`, or a bare `- path.md` where the page titles itself.
    nav = re.findall(r"[:-]\s+(\S+\.md)\s*$", (ROOT / "mkdocs.yml").read_text(), flags=re.MULTILINE)
    text = (DOCS / "llms.txt").read_text()
    assert text.startswith("# paceapi\n\n> ")
    listed = re.findall(r"^- \[[^\]]+\]\((\S+)\): \S.+$", text, flags=re.MULTILINE)
    assert sorted(listed) == sorted(address_of(page) for page in nav)
    # Nothing that looks like a link to a page and was not counted above.
    assert text.count("](") == len(listed)
