"""Rate limits in a Starlette app, with no FastAPI in it."""

from starlette.applications import Starlette
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# --8<-- [start:imports]
from paceapi import Limiter, authenticated_user, client_ip, first_of
from paceapi.integrations.starlette import PaceMiddleware, limited

# --8<-- [end:imports]


class TokenAuth(AuthenticationBackend):
    """Stands in for real authentication: the token is the user's name."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, SimpleUser] | None:
        token = conn.headers.get("Authorization", "").removeprefix("Bearer ")
        return (AuthCredentials(["authenticated"]), SimpleUser(token)) if token else None


# --8<-- [start:key]
# A signed-in caller is counted as that user, and anyone else by address.
caller = first_of(authenticated_user, client_ip)
# --8<-- [end:key]


def create_app(limiter: Limiter) -> Starlette:
    # --8<-- [start:endpoint]
    @limited(limiter, "2/minute", key=caller)
    async def search(request: Request) -> JSONResponse:
        return JSONResponse({"query": request.query_params.get("q", "")})

    # --8<-- [end:endpoint]

    # --8<-- [start:failures]
    # Only a login that ends in a 401 counts. The decorator sees the status
    # of the response, whether the endpoint returns it or raises it.
    @limited(limiter, "3/minute", count="failures", failures={401})
    async def login(request: Request) -> JSONResponse:
        try:
            attempt = (await request.json())["password"]
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"detail": "Send a JSON object with a password."}, status_code=400)
        if attempt != "correct horse":
            return JSONResponse({"detail": "Wrong password."}, status_code=401)
        return JSONResponse({"signed in": True})

    # --8<-- [end:failures]

    async def home(request: Request) -> JSONResponse:
        return JSONResponse({"path": request.url.path})

    # --8<-- [start:app]
    return Starlette(
        routes=[
            Route("/", home),
            Route("/search", search),
            Route("/login", login, methods=["POST"]),
        ],
        middleware=[
            # Authentication goes first, so that the limit can see who is calling.
            Middleware(AuthenticationMiddleware, backend=TokenAuth()),
            Middleware(PaceMiddleware, limiter=limiter, limit="100/minute", key=caller),
        ],
    )
    # --8<-- [end:app]


limiter = Limiter()
app = create_app(limiter)
