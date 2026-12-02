"""The recipes, under the conditions their pages warn about."""

import asyncio
import json
from collections.abc import Sequence

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Scope

from paceapi import FixedWindow, Limiter, MemoryStore, TokenBucket
from paceapi.stores.limiting import Bucket, Decision
from paceapi.testing import FrozenClock
from tests.examples.test_examples import build, load


def guess(client: TestClient, username: str, attempt: str = "guess") -> int:
    """Try to sign in, and say how it was answered. The password is wrong unless given."""
    return client.post("/login", json={"username": username, "password": attempt}).status_code


def test_the_login_recipe_looks_a_name_up_as_it_counts_it() -> None:
    # If the key folded a name and the lookup did not, a name written another way would be
    # an account for the count and no account for the login.
    app, _ = build("login_attempts")
    with TestClient(app) as client:
        assert guess(client, "  ADA ", "correct horse") == 200


def test_the_login_recipe_caps_one_password_tried_on_many_accounts() -> None:
    # A new account each time never uses up any one account's five.
    app, clock = build("login_attempts")
    answers: list[int] = []
    with TestClient(app) as client:
        for minute in range(2):  # the ordinary limit lets twenty attempts a minute through
            answers += [guess(client, f"user-{minute}-{number}") for number in range(15)]
            clock.advance(60)
        refused = client.post("/login", json={"username": "one-more", "password": "guess"})
    assert answers == [401] * 30
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) > 15 * 60  # the hour's limit, not an account's


def test_the_starlette_login_answers_a_body_it_cannot_read_without_counting_it() -> None:
    app = load("starlette_app").create_app(Limiter(clock=FrozenClock(), algorithm=FixedWindow()))
    wrong = {"password": "guess"}
    with TestClient(app) as client:
        unreadable = [client.post("/login", content=b"not json") for _ in range(4)]
        assert [reply.status_code for reply in unreadable] == [400] * 4
        assert client.post("/login", json=["a", "list"]).status_code == 400
        # None of those was a wrong password, and all three of those are still to come.
        assert [client.post("/login", json=wrong).status_code for _ in range(4)] == [
            401,
            401,
            401,
            429,
        ]


# A streamed reply, and a caller who hangs up part of the way through


class Slow:
    """A memory store that waits a moment before it answers, as one over a network does."""

    def __init__(self) -> None:
        self._inner = MemoryStore()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(0.01)
        return await self._inner.apply(buckets, cost=cost, force=force, now=now)


async def hang_up_after_two_words(app: FastAPI, spec: str) -> None:
    """Ask for a streamed reply as a server would, and leave once two words have arrived.

    A server that speaks ASGI 2.3 tells the app the caller has gone, and the app cancels
    the reply. One that speaks 2.4 fails the next thing the app tries to send.
    """
    asked = False
    gone = asyncio.Event()
    words = 0

    async def receive() -> Message:
        nonlocal asked
        if not asked:
            asked = True
            body = json.dumps({"prompt": "one two three four"}).encode()
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        nonlocal words
        if message["type"] == "http.response.body" and message.get("body"):
            words += 1
            if words == 2:
                gone.set()
            if words > 2 and spec == "2.4":
                msg = "the caller has gone"
                raise OSError(msg)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec},
        "http_version": "1.1",
        "method": "POST",
        "path": "/chat/stream",
        "raw_path": b"/chat/stream",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"x-api-key", b"acme-key")],
        "client": ("203.0.113.7", 50000),
        "server": ("testserver", 80),
    }
    try:
        await app(scope, receive, send)
    except Exception as error:  # noqa: BLE001 - how a 2.4 server learns the app noticed
        assert type(error).__name__ == "ClientDisconnect"  # noqa: PT017
    await asyncio.sleep(0.1)  # whatever the app left running has finished


def test_one_budget_is_spent_on_both_routes() -> None:
    # The budget is a customer's, whichever route spends it. Without a scope each route
    # would keep a budget of its own, and a customer in debt on one would have the other.
    app = load("token_budget").create_app(Limiter(algorithm=TokenBucket()))
    acme = {"X-Api-Key": "acme-key"}
    with TestClient(app) as client:
        for _ in range(3):  # 400 tokens a reply: the third leaves 200 owing
            assert client.post("/chat", json={"prompt": "hello"}, headers=acme).status_code == 200
        streamed = client.post("/chat/stream", json={"prompt": "one two"}, headers=acme)
        assert streamed.status_code == 429
        globex = client.post(
            "/chat/stream", json={"prompt": "one two"}, headers={"X-Api-Key": "globex-key"}
        )
        assert globex.status_code == 200  # another customer's budget is untouched


@pytest.mark.anyio
async def test_a_reply_streamed_to_the_end_is_charged_in_full() -> None:
    limiter = Limiter(Slow(), algorithm=TokenBucket())
    app = load("token_budget").create_app(limiter)
    with TestClient(app) as client:
        reply = client.post(
            "/chat/stream", json={"prompt": "one two three"}, headers={"X-Api-Key": "acme-key"}
        )
    assert (reply.status_code, reply.text) == (200, "ONE TWO THREE ")
    left = await limiter.hit("customer:acme", "1000/day", cost=0, scope="tokens")
    assert left.remaining == 700


@pytest.mark.anyio
@pytest.mark.parametrize(("spec", "charged"), [("2.3", 200), ("2.4", 300)])
async def test_a_caller_who_hangs_up_is_charged_for_what_was_sent(spec: str, charged: int) -> None:
    # The store waits, so the charge is still on its way when the reply is cancelled.
    limiter = Limiter(Slow(), algorithm=TokenBucket())
    app = load("token_budget").create_app(limiter)
    assert isinstance(app, FastAPI)
    await hang_up_after_two_words(app, spec)
    left = await limiter.hit("customer:acme", "1000/day", cost=0, scope="tokens")
    assert 1000 - left.remaining == charged
