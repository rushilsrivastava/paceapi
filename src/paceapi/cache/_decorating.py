"""What a namespace decorates with: functions whose results are kept, and routes."""

from collections.abc import Callable, Sequence

from paceapi.cache import _decorators as decorators
from paceapi.cache._handle import Handle


class Decorating:
    """The decorators of a [`Namespace`][paceapi.cache.namespace.Namespace].

    They are a namespace's own methods, kept in a module of their own.
    """

    _handle: Handle

    def cached[**P, T](  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        resource: str,
        *,
        entity: decorators.Entity | None = None,
        key: decorators.Key | None = None,
        ttl: float | None = None,
        type: type[object] | None = None,
        stale: float | None = None,
        refresh_after: float | None = None,
        lock: bool = False,
    ) -> Callable[[decorators.AsyncFunction[P, T]], decorators.AsyncFunction[P, T]]:
        """Cache what an async function returns, by its arguments.

        ```python
        @users.cached("orders", entity="user_id", ttl=300)
        async def load_orders(user_id: int, page: int = 1) -> list[Order]: ...
        ```

        The decorated function has the same arguments and returns the same
        type. A call with arguments it has seen returns what it kept, and
        callers that ask for the same missing value at the same moment
        share one call. Every argument counts, by name and with defaults
        filled in, so `f(1)` and `f(user_id=1)` are one call. Invalidating
        the resource covers every set of arguments.

        Args:
            resource: The name the values are kept under in this namespace.
            entity: Which entity a call's value belongs to: the name of an
                argument, or a function of the arguments it names. If it
                gives `None` the call skips the cache: nothing is read or
                kept, and observers are told `skip`. Leave it out on a
                handle that has an entity already, or for values that belong
                to no entity.
            key: What the key is made from, when it is not every argument:
                the names of those that count, or a function of the
                arguments it names. Needed when an argument is something
                like a database session, which cannot be part of a key.
            ttl: How many seconds to keep each value. Defaults to the
                namespace's, and then to the cache's.
            type: The type the values are kept and come back as. Defaults
                to what the function says it returns. `object`, or a
                function that does not say, keeps plain JSON.
            stale: For this many seconds after a value's time is up, it is
                still returned at once, and the function is called behind
                the call to replace it. One slow call is then made by
                nobody in particular, instead of by everyone who asks in
                the meantime.
            refresh_after: From this age in seconds, a value that is still
                in its time is returned and replaced the same way, so that
                one in steady use never runs out. Less than the time to
                live.
            lock: Whether the function is called once across every process
                that shares the store, as for
                [`get_or_set`][paceapi.cache.namespace.Namespace.get_or_set].
                With `stale` or `refresh_after`, one process replaces a
                value that is running out and the others leave it to it.

        A call behind is made after the call that set it off has returned,
        with that call's arguments. So with `stale` or `refresh_after` the
        function must not rely on anything that ends with a request, such
        as a database session that a dependency opened and has closed
        since: let it open what it needs itself.

        A call behind that fails is told to observers as a `refresh` error
        and logged, the value is left alone for a few seconds before it is
        tried again, and the old one goes on being returned until the
        store drops it. [`Cache.drain`][paceapi.cache.cache.Cache.drain]
        waits for the calls that are running behind.

        Raises:
            TypeError: If no time to live was given anywhere; and, when the
                function is decorated, if it is not async, `entity` or `key`
                names something that is not one of its arguments or is a
                function that could not be called with them by name (an
                async one, or one that takes an argument by position
                only), `entity` names an argument whose type could not be
                an entity's, or what it returns cannot be worked out or
                kept.
            ValueError: If the resource is empty, a time is not more than
                zero and finite, or `refresh_after` is not less than the
                time to live.
        """
        here = self._handle
        times = decorators.times(
            here, here.keep("cached", ttl), stale=stale, refresh_after=refresh_after, lock=lock
        )
        return decorators.cached(here, resource, entity=entity, key=key, times=times, kind=type)

    def response(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        resource: str,
        *,
        entity: decorators.Entity | None = None,
        key: decorators.Key | None = None,
        ttl: float | None = None,
        type: type[object] | None = None,
        client_ttl: float | None = None,
        shared: bool = False,
        vary: Sequence[str] = (),
        methods: Sequence[str] = ("GET", "HEAD"),
    ) -> decorators.EndpointDecorator:
        """Keep the responses of a route.

        ```python
        @router.get("/preferences")
        @users.response("preferences", entity=lambda user: user.id, ttl=300)
        async def preferences(user: CurrentUser, db: Db) -> Preferences: ...
        ```

        It goes on the endpoint itself, under the route decorator and
        under anything else that checks the request. FastAPI calls an
        endpoint after every dependency of its route, so a kept response
        is never sent to a request that authentication turned away. On a
        plain Starlette endpoint, which has no dependencies, whatever is
        to run before a kept response is sent has to be a decorator
        written above this one.

        A response is told by the request: its method, the route as it was
        declared, the path and query parameters, and the headers named in
        `vary`. The endpoint's other arguments are no part of it, so a
        session or a client among them does no harm.

        A request that says who it is from, with an `Authorization` header
        or a cookie, is kept a response of its own: what it carries in
        those headers is part of what tells responses apart. Two requests
        that carry the same there are taken for one caller's, so those
        headers have to be what tells your users apart. Requests that
        carry neither share one. With `shared=True` every caller who is let in is sent
        the same. Either way, what is sent to a request that says who it
        is from is sent with `Cache-Control: private`. The headers looked
        at are the cache's `credentials`.

        An endpoint that returns a `Response` has its status, headers and
        bytes kept, and they are sent again as they were. Anything else is
        kept as the type the endpoint returns, and FastAPI makes a response
        of it each time, with what the endpoint put on its `Response`
        parameter. Nothing is kept of a response that did not succeed,
        sets a cookie, is streamed, has a background task, says `no-store`
        or `no-cache`, or depends on a request header that `vary` does
        not name; nor of one that says it is `private`, unless it is kept
        as one caller's own. Requests that arrive together while nothing
        is kept each call the endpoint.

        Each response has an `ETag`, and a request whose `If-None-Match`
        matches is answered 304. A request can ask with `Cache-Control`
        for a response made for it (`no-cache`), or for nothing to be read
        or kept (`no-store`). `Cache-Status` says what was done.

        An endpoint that is not `async` is run in a thread, as FastAPI
        runs it. What FastAPI does with its result afterwards, checking it
        against a response model for one, then happens on the event loop
        and not in that thread.

        Args:
            resource: What the responses are filed under, for
                [`invalidate`][paceapi.cache.namespace.Namespace.invalidate].
            entity: What the response is about, so that it can be
                invalidated with it: the name of an argument of the
                endpoint, or a function of some, as for
                [`cached`][paceapi.cache.namespace.Namespace.cached]. It
                says nothing of who may be sent the response. A request it
                gives `None` for is answered without the cache.
            key: More to tell responses by, from the endpoint's arguments:
                names, or a function of some.
            ttl: How many seconds to keep a response, if not the
                namespace's own.
            type: The type the endpoint returns, where it does not say or
                says it in a way that cannot be kept.
            client_ttl: How many seconds whoever receives a response may
                keep it, sent as `Cache-Control: max-age`. Apart from `ttl`.
            shared: Whether one response is shared by every caller who is
                let in, although their requests say who they are from.
            vary: Request headers the response depends on. They are part
                of what tells responses apart, and are sent as `Vary`.
            methods: The methods whose responses are kept. One that has a
                body needs `key`.

        Returns:
            A decorator for an endpoint, async or not. What it gives back
            is async.

        Raises:
            TypeError: If an option is of the wrong kind, no time to live
                is known, `methods` names a method with a body and there
                is no `key`, `entity` names an argument that could not be
                one, or the endpoint yields its response or is a WebSocket
                endpoint.
            ValueError: If a time is out of range, `vary` names `*` or
                what could never be a header's name, or `methods` names
                nothing.
        """
        from paceapi.integrations import _responses  # noqa: PLC0415 - only this needs a request

        here = self._handle
        return _responses.response(
            here,
            resource,
            entity=entity,
            key=key,
            keep=here.keep("response", ttl),
            kind=type,
            client_ttl=client_ttl,
            shared=shared,
            vary=vary,
            methods=methods,
        )

    def invalidates[**P, T](
        self, resource: str | None = None, *, entity: decorators.Entity | None = None
    ) -> Callable[[decorators.AsyncFunction[P, T]], decorators.AsyncFunction[P, T]]:
        """Invalidate what is cached here whenever an async function returns.

        ```python
        @users.invalidates("orders", entity="user_id")
        async def place_order(user_id: int, order: Order) -> None: ...
        ```

        The function runs first. If it raises, nothing is invalidated.

        Args:
            resource: The resource to invalidate, or `None` for everything
                of the entity, or of the namespace when there is no entity.
            entity: Which entity the call was about, as for
                [`cached`][paceapi.cache.namespace.Namespace.cached]. If it
                gives `None`, nothing is invalidated and observers are told
                `skip`.

        Raises:
            TypeError: When the function is decorated, if it is not async,
                or `entity` names something that is not one of its arguments
                or an argument whose type could not be an entity's.
            ValueError: If the resource is empty.
            Exception: When the function is called: whatever the store
                raised, if it could not invalidate. The function has run by
                then.
        """
        return decorators.invalidates(self._handle, resource, entity=entity)
