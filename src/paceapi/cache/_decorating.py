"""The decorators of a namespace: cached functions, cached responses and invalidation."""

from collections.abc import Callable, Sequence

from paceapi.cache import _decorators as decorators
from paceapi.cache._handle import Handle


class Decorating:
    """The decorators of a [`Namespace`][paceapi.cache.namespace.Namespace].

    They are methods of `Namespace`, defined in a module of their own.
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
        """Cache the return value of an async function, keyed by its arguments.

        ```python
        @users.cached("orders", entity="user_id", ttl=300)
        async def load_orders(user_id: int, page: int = 1) -> list[Order]: ...
        ```

        The decorated function has the same parameters and the same return
        type.

        - **Hits and concurrent misses:** A call with arguments seen before
          returns the cached value. Callers that request the same missing
          value at the same moment share one call to the function, as long
          as the store can be read and no invalidation lands between
          their reads. If a read fails, or the cache is disabled, each
          caller calls the function itself.
        - **Cache key:** Every argument is part of the key, by parameter
          name and with defaults applied, so `f(1)` and `f(user_id=1)` are
          the same call.
        - **Invalidation:** Invalidating the resource covers every set of
          arguments.
        - **Background refresh:** With `stale` or `refresh_after`, a
          refresh runs after the call that triggered it has returned, with
          that call's arguments. The function must therefore not depend on
          anything request-scoped, such as a database session that a
          dependency opened and has since closed: it should open what it
          needs itself.
        - **Failed refresh:** A background refresh that fails is reported
          to observers as a `refresh` error and logged. The value is not
          refreshed again for a few seconds, and the existing value is
          still returned until the store drops it.
          [`Cache.drain`][paceapi.cache.cache.Cache.drain] waits for the
          refreshes that are running.

        Args:
            resource: The name the values are stored under in this
                namespace.
            entity: The entity a call's value belongs to: the name of a
                parameter, or a callable over the parameters it names. If
                it returns `None` or blank text, the call bypasses the
                cache: nothing is read or stored, and observers are
                notified of a `skip`.
                Omit it on a handle that already has an entity, and for
                values that belong to no entity.
            key: What the cache key is built from, when it is not every
                argument: the names of the parameters to include, or a
                callable over the parameters it names. Required when an
                argument cannot be part of a key, as a database session
                cannot.
            ttl: The TTL in seconds for each value. Defaults to the
                namespace's, and then to the cache's.
            type: The type the values are stored and returned as. Defaults
                to the function's return annotation. With `object`, or a
                function with no return annotation, values are stored as
                plain JSON.
            stale: Seconds after a value's TTL has passed during which it
                is still returned immediately, while the function is
                called in the background to replace it. The one slow call
                then runs in the background, where no caller waits for it,
                instead of delaying every caller that arrives in the
                meantime.
            refresh_after: The age in seconds from which a value still
                within its TTL is returned and replaced in the same way,
                so that a value in steady use never expires. Must be less
                than the TTL.
            lock: Whether the function is called once across every process
                that shares the store, as for
                [`get_or_set`][paceapi.cache.namespace.Namespace.get_or_set].
                With `stale` or `refresh_after`, one process refreshes an
                expiring value and the others leave it to that process.

        Raises:
            TypeError: If no TTL is set anywhere. At decoration time, if
                the function is not async; `entity` or `key` names
                something that is not one of its parameters, or is a
                callable that cannot be called with them by name (an
                async one, or one with a positional-only parameter);
                `entity` names a parameter annotated with a type that
                cannot be an entity (an entity is a `str`, an `int` or a
                `UUID`); or its return type cannot be resolved or stored.
            ValueError: If the resource is empty, a duration is not
                greater than zero and finite, or `refresh_after` is not
                less than the TTL.
        """
        here = self._handle
        times = decorators.times(
            here, here.keep("cached", ttl), stale=stale, refresh_after=refresh_after, lock=lock
        )
        return decorators.cached(here, resource, entity=entity, key=key, times=times, kind=type)

    def response(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        resource: str | None = None,
        *,
        entity: decorators.Entity | None = None,
        key: decorators.Key | None = None,
        ttl: float | None = None,
        client_ttl: float | None = None,
        shared: bool = False,
        vary: Sequence[str] = (),
        methods: Sequence[str] = ("GET", "HEAD"),
    ) -> decorators.EndpointDecorator:
        """Cache the responses of a route.

        ```python
        @router.get("/preferences")
        @users.response("preferences", entity=lambda user: user.id, ttl=300)
        async def preferences(user: CurrentUser, db: Db) -> Preferences: ...
        ```

        Place it on the endpoint itself, below the route decorator and
        below any other decorator that checks the request. FastAPI calls
        an endpoint after every dependency of its route, so a cached
        response is never sent to a request that authentication rejected.
        A plain Starlette endpoint has no dependencies: anything that must
        run before a cached response is sent has to be a decorator placed
        above this one.

        - **Cache key:** Built from the request: its method, the route as
          it was declared, the path and query parameters, and the headers
          listed in `vary`. On a FastAPI route, the query parameters are
          those the endpoint and its dependencies declare. One that none
          of them declares is left out, also where it is read off the
          request: declare it, or add it with `key`. On a plain Starlette
          route, it is the whole query string. The endpoint's other
          arguments are not part of the key, so a session or a client
          among them is harmless.
        - **Signed-in requests:** A request is signed in when it carries
          one of the cache's `credentials` headers (`Authorization` or
          `Cookie` when the cache names none), or when Starlette's
          `AuthenticationMiddleware` has authenticated it. On a FastAPI
          route, a header that one of the route's security schemes
          reads, such as the one `APIKeyHeader` names, counts as a
          `credentials` header whether or not the cache names it: a
          request that carries it is signed in, and gets its own copy
          only when the cache's `credentials` list that header or the
          authenticated user has an `identity`.
          Requests that are not signed in share one copy.
        - **Per caller:** A signed-in request gets its own cached copy
          when the cache knows what identifies the caller: the cache was
          created with `credentials=[...]`, or the authenticated user's
          `identity` is a string, an integer or a UUID. The values of the
          credential headers, the identity and the scopes Starlette's
          authentication gave the request are part of the cache key. Two
          requests with the same values are treated as one caller, so
          the headers you name must identify your users, and an
          `identity` must be unique across your app. Any other signed-in
          request is not cached, which is logged once per route.
        - **`shared=True`:** Every caller the route admits is sent the
          same copy.
        - **`Cache-Control: private`:** On either kind of route, a response
          the endpoint returns to a signed-in request
          is sent with `Cache-Control: private`, and an endpoint's
          own `public` is removed from it (logged once per route). An
          `HTTPException` the endpoint raises, and a request whose method
          is not in `methods`, are sent as they are.
        - **What is cached:** The response's status, headers and body
          bytes, which are sent again unchanged. For a FastAPI endpoint
          that returns a value, that is the response FastAPI builds from
          it: validated and serialized with the route's `response_model`
          and `response_model_*` settings, with the route's status code
          and response class. A cache hit validates and serializes
          nothing. Headers a dependency set on the `Response` parameter,
          such as a rate limit's, are sent with every response and are
          not stored. A header the endpoint set on it is stored, and
          replaces a dependency's header of the same name.
        - **What is not cached:** A response that is not successful, sets
          a cookie, is streamed, has a background task, sends `no-store`
          or `no-cache`, or depends on a request header that `vary` does
          not list. A response that sends `private` is cached only as one
          caller's own copy. A cookie, a streamed body, a background task
          and an unlisted `Vary` header are each logged once per route.
        - **Concurrent misses:** Requests that arrive together on a miss
          each call the endpoint.
        - **HTTP semantics:** Each response has an `ETag`, and a request
          whose `If-None-Match` matches it is answered with `304`. A
          request can send `Cache-Control: no-cache` for a freshly
          computed response, or `no-store` to bypass the cache for both
          reading and storing. `Cache-Status` reports what the cache did.
        - **Sync endpoints:** A sync `def` endpoint runs in a worker
          thread, as it does under FastAPI. So does the validation of the
          value it returned, unless the request bypassed the cache:
          FastAPI then validates the value on the event loop.

        Args:
            resource: The resource the responses are stored under, for
                [`invalidate`][paceapi.cache.namespace.Namespace.invalidate].
                Defaults to the endpoint's name: `@users.response()` on
                `async def preferences` stores them under `"preferences"`.
                Renaming the endpoint then renames the resource. Two
                endpoints with the same name in one namespace share a
                resource, and are invalidated together. Their responses
                are cached separately when their routes differ, because
                the declared route is part of the cache key.
            entity: The entity the response is about, so that it can be
                invalidated with that entity: the name of an endpoint
                parameter, or a callable over endpoint parameters, as for
                [`cached`][paceapi.cache.namespace.Namespace.cached]. It
                does not decide who may be sent the response. A request
                for which it returns `None` or blank text, as a path
                parameter of spaces is, bypasses the cache.
            key: Additional parts of the cache key, taken from the
                endpoint's arguments: parameter names, or a callable over
                endpoint parameters.
            ttl: The TTL in seconds for a response. Defaults to the
                namespace's.
            client_ttl: Seconds the recipient of a response may cache it,
                sent as `Cache-Control: max-age`. Defaults to the
                namespace's, and then to the cache's. With none of the
                three, a response is sent with the seconds it has left in
                this cache, so that the recipient's copy expires when
                this one does. A response that is not `private` is sent
                no `max-age` by default on a route with `key`, or with an
                `entity` worked out from anything but path parameters: a
                cache that callers share tells responses apart by the URL
                and the headers in `Vary` alone. Set `client_ttl`, here,
                on the namespace or on the cache, to send one.
                A recipient that has a copy does not see
                an invalidation: pass `0`, which has it revalidate every
                time, where a response must not be served after it is
                invalidated.
                A signed-in request that carries no credential header
                is sent `Cache-Control: private, no-store` instead,
                unless the route is `shared=True`: a browser's cache
                could not tell that caller's requests from the next
                user's.
            shared: Whether one copy is shared by every caller the route
                admits, even though their requests are signed in.
            vary: Request headers the response depends on. They are part
                of the cache key, and are sent as `Vary`.
            methods: The methods whose responses are cached. A method with
                a request body requires `key`.

        Returns:
            A decorator for a sync or async endpoint. The decorated
            endpoint is async.

        Raises:
            TypeError: If an option has the wrong type, no TTL is set
                anywhere, no `resource` is given and the endpoint has no
                name of its own (a lambda, a `functools.partial`, a
                method of a class-based view),
                `methods` lists a method with a body and there is no
                `key`, `entity` names a parameter annotated with a type
                that cannot be an entity (an entity is a `str`, an `int`
                or a `UUID`), or the endpoint is a generator function or
                a WebSocket endpoint.
            ValueError: If a duration is out of range, `vary` lists `*` or
                a value that is not a valid header name, or `methods` is
                empty.
        """
        from paceapi.integrations import _responses  # noqa: PLC0415 - only this needs a request

        here = self._handle
        return _responses.response(
            here,
            resource,
            entity=entity,
            key=key,
            keep=here.keep("response", ttl),
            client_ttl=client_ttl,
            shared=shared,
            vary=vary,
            methods=methods,
        )

    def invalidates[**P, T](
        self, resource: str | None = None, *, entity: decorators.Entity | None = None
    ) -> Callable[[decorators.AsyncFunction[P, T]], decorators.AsyncFunction[P, T]]:
        """Invalidate cached values each time an async function returns.

        ```python
        @users.invalidates("orders", entity="user_id")
        async def place_order(user_id: int, order: Order) -> None: ...
        ```

        The function runs first. If it raises, nothing is invalidated.

        Args:
            resource: The resource to invalidate, or `None` for everything
                of the entity, or of the namespace when there is no
                entity.
            entity: The entity the call was about, as for
                [`cached`][paceapi.cache.namespace.Namespace.cached]. If
                it returns `None` or blank text, nothing is invalidated
                and observers are notified of a `skip`.

        Raises:
            TypeError: At decoration time, if the function is not async,
                or `entity` names something that is not one of its
                parameters, or a parameter annotated with a type that
                cannot be an entity (an entity is a `str`, an `int` or a
                `UUID`).
            ValueError: If the resource is empty.
            Exception: At call time, the store's error if the invalidation
                failed. The function has already run by then.
        """
        return decorators.invalidates(self._handle, resource, entity=entity)
