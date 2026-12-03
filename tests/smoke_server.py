"""Serve an example with a real server, and ask it for three routes.

Every test drives an app inside its own process, with no server and no
socket in between. This is the one check that has both. CI runs it in a
job of its own, and `just smoke` runs it here.
"""

import socket
import subprocess
import sys
import time

import httpx

APP = "examples.production_api:app"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def until_it_answers(client: httpx.Client, *, within: float) -> None:
    """Ask until the server answers, and give up after so many seconds."""
    deadline = time.monotonic() + within
    while True:
        try:
            client.get("/healthz")
        except httpx.TransportError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
        else:
            return


def main() -> None:
    port = free_port()
    command = [sys.executable, "-m", "uvicorn", APP, "--port", str(port), "--log-level", "warning"]
    server = subprocess.Popen(command)  # noqa: S603 - a command of our own, and no shell
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            until_it_answers(client, within=20)
            health = client.get("/healthz")
            assert health.status_code == 200, health.text
            first, again = client.get("/catalog"), client.get("/catalog")
            assert first.status_code == again.status_code == 200, again.text
            assert "x-ratelimit-remaining" in first.headers, first.headers
            assert "hit" in again.headers["cache-status"], again.headers
            nobody = client.get("/me/projects")
            assert nobody.status_code == 401, nobody.text
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    sys.stdout.write("Served over a socket: a health check, a cached page and a 401.\n")


if __name__ == "__main__":
    main()
