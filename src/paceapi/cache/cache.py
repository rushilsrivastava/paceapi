"""A cache that stores values for a limited time: `Cache`."""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from functools import partial
from typing import final

from paceapi._clocks import a_clock
from paceapi._headers import names_of_headers
from paceapi.cache._backend import Backend
from paceapi.cache._checks import (
    a_cache_store,
    a_caller_key,
    a_serializer,
    an_instance,
    named,
    plain_observers,
    whole,
    yes_or_no,
)
from paceapi.cache._handle import Handle
from paceapi.cache._names import cache_token, keys_under, of_another_release
from paceapi.cache._values import Keeping, for_clients, fraction, lifetime, seconds
from paceapi.cache.namespace import Namespace
from paceapi.cache.serializers import JSONSerializer, Serializer
from paceapi.clock import Clock
from paceapi.keys import Key
from paceapi.observe import CacheObserver
from paceapi.stores._names import part
from paceapi.stores.caching import CacheStore
from paceapi.stores.memory import MemoryStore

_ALL = (None, None, None)
"""How an event names the whole cache: no namespace, no entity, no resource."""


@final
class Cache:
    """Cache values so that they are not recomputed on every call.

    ```python
    cache = Cache()
    users = cache.namespace("user")

    await users.entity(42).set("profile", profile, ttl=600)
    profile = await users.entity(42).get("profile")
    ```

    A value is addressed by a namespace, an optional entity within it, and
    a resource: `user` / `42` / `profile`. Every value has a TTL, and
    expires when it has passed.

    Values are stored as JSON (strings, numbers, booleans, `None`, and
    lists and dictionaries of those) unless the cache or the namespace is
    given another serializer.

    A store failure is logged on the `paceapi` logger, whether or not
    the cache has observers: as a warning where the cache covered for
    it, and as an error where it is raised. Each is logged at most once
    per minute while it lasts.

    Args:
        store: The store that holds the values. Defaults to a new
            [`MemoryStore`][paceapi.stores.memory.MemoryStore], which is
            not shared between processes.
        ttl: The TTL in seconds for a value when neither the call nor the
            namespace sets one. With none of the three, storing a value
            raises an error.
        client_ttl: Seconds a client may cache a response that
            [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
            or `ResponseCacheMiddleware` caches, sent as
            `Cache-Control: max-age`, when neither the route nor the
            namespace sets one. With none of the three, a response is
            sent with the seconds it has left in this cache; see
            `Namespace.response` for the routes that are sent none. Pass
            `0` to have clients revalidate every time.
        clock: The time source. Pass one to control time in tests. By
            default the store uses its own clock. It can be set later, as
            [`clock`][paceapi.cache.cache.Cache.clock].
        prefix: The prefix of every name this cache uses in the store.
            Two caches that share a store need different prefixes.
        serializer: The serializer that converts values to bytes and back.
            Defaults to a
            [`JSONSerializer`][paceapi.cache.serializers.JSONSerializer].
            A namespace can be given its own. A response cached by
            [`response`][paceapi.cache.namespace.Namespace.response] is
            stored as its body bytes and does not pass through it.
        jitter: The maximum fraction of the TTL, from 0 up to but not
            including 1, by which the TTL of a computed value is randomly
            shortened: with 0.1, a value computed with a TTL of 600
            seconds is stored for between 540 and 600. Values computed at
            the same moment then do not all expire, and get recomputed,
            at the same moment. A value stored with `set` keeps its exact
            TTL.
        release: An identifier for this release of your app, such as the
            commit it was built from. With one, a value is cached for the
            release that computed it. While two releases run side by side,
            as they do during a rolling deploy, neither reads what the
            other cached, and nothing has to be cleared on deploy. An
            invalidation by either release still applies to both, and so
            does a `set` or a `delete`, which signals that the data has
            changed: the other release's value for that name is then a
            miss. The trade-off is a cache that starts empty with every
            release. The values of a namespace created with
            `persistent=True` are shared across releases.
        store_timeout: The maximum time one store call may take, in
            seconds. A read that exceeds it is a miss. A change that
            exceeds it raises `TimeoutError`, although the store may
            still have applied it. `None` waits for the store
            indefinitely. The removal sweep of a purge, and of
            `purge_other_releases()`, is not timed; a purge's invalidation
            is.
        lock_ttl: For values computed with `lock=True`: seconds the
            store's lock is held before it expires on its own, in case
            the process that acquired it is gone. Set it longer than such
            a value takes to compute.
        lock_wait: For values computed with `lock=True`: seconds a caller
            waits for a value another process is computing before it
            computes the value as well. Set it shorter than your callers
            are themselves willing to wait: a caller that gives up first
            gets nothing.
        enabled: Whether caching is enabled. When false, the store is
            never called: every value is computed each time it is
            requested, and is returned in the same form as a cached
            value; nothing is stored, invalidated or removed. Use it to
            run without the store, and in tests. A change requested
            meanwhile (a `set`, a `delete`, an invalidation) is not lost:
            when the cache is enabled again, everything cached before is
            invalidated before anything is read, so nothing the change
            would have affected is served. Other processes that share the
            store do not see the invalidation until then.
        observers: Observers notified of every cache operation and every
            store failure. Their methods are called synchronously. An
            observer that raises is logged, and the call continues.
        credentials: The request headers your callers sign in with, such
            as `["Authorization", "Cookie"]`. With a list, a route cached
            with [`response`][paceapi.cache.namespace.Namespace.response]
            stores a separate copy for each caller whose request carries
            one of them. List every such header: a request that carries
            none of them is treated as not signed in, and shares the copy
            cached for anonymous requests. The list is also the default
            for the requests that
            [`ResponseCacheMiddleware`][paceapi.integrations.starlette.ResponseCacheMiddleware]
            passes through to the app. With `None`, a request that
            carries `Authorization` or `Cookie` is not cached by such a
            route, unless Starlette's `AuthenticationMiddleware` has
            authenticated it as a user with an `identity`. On a FastAPI
            route, a header that one of the route's security schemes
            reads, such as the one `APIKeyHeader` names, says who is
            calling whether or not it is listed: a request that carries
            it is not cached unless the list names that header, or the
            request is from such an authenticated user.
        caller: A [key][paceapi.keys.Key] that returns who a request is
            from, such as the signed-in user's ID as text. With one, a
            route cached with
            [`response`][paceapi.cache.namespace.Namespace.response]
            stores one copy for each caller the key names, whichever
            token or cookie the request carries, so a user who signs in
            again is still sent their cached copy. Every request the key
            returns the same text for is sent the same copy without the
            endpoint running, so return a name your app has verified,
            never a value the client chooses, and include in it whatever
            else changes what the caller may be sent, such as the
            permissions of the credential. The scopes Starlette's
            `AuthenticationMiddleware` gave a request are kept with the
            name. A key with one parameter annotated `Request` or
            `HTTPConnection` is called with the request. Any other key is
            resolved by FastAPI as a dependency of each such route, and
            can use the app's own sign-in dependency. A key that could be
            either, because its parameter has no annotation or one that
            cannot be read, is rejected when a route is decorated. For a
            request the key returns `None` or
            blank text for, the cache behaves as it does without
            `caller`, so return `None` only for a request that is not
            signed in. A route cached with `shared=True` and
            [`ResponseCacheMiddleware`][paceapi.integrations.starlette.ResponseCacheMiddleware]
            do not call the key.

    Raises:
        TypeError: If the store or the serializer is a class instead of
            an instance or is not a valid cache store or serializer, an
            observer's methods are async, `credentials` is neither `None`
            nor a list of header names, `caller` is not a key, can
            identify a caller by client address alone or is
            `authenticated_user`, or an argument has the wrong type.
        ValueError: If a duration is not greater than zero and finite,
            `client_ttl` is less than zero or not finite, the prefix or
            the release is empty, the jitter is not at least 0 and less
            than 1, or `credentials` holds something that could not be a
            header's name.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and all but the store keyword-only
        self,
        store: CacheStore | None = None,
        *,
        ttl: float | None = None,
        client_ttl: float | None = None,
        clock: Clock | None = None,
        prefix: str = "pace",
        serializer: Serializer | None = None,
        jitter: float = 0.0,
        release: str | None = None,
        store_timeout: float | None = 1.0,
        lock_ttl: float = 30.0,
        lock_wait: float = 5.0,
        enabled: bool = True,
        observers: Sequence[CacheObserver] = (),
        credentials: Sequence[str] | None = None,
        caller: Key | None = None,
    ) -> None:
        an_instance("store", store)
        a_clock(clock)
        self._ttl = None if ttl is None else lifetime(ttl)
        self._client_ttl = for_clients(client_ttl)
        self._jitter = fraction("jitter", jitter)
        self._release = None if release is None else named("release", release)
        timeout = None if store_timeout is None else seconds("store_timeout", store_timeout)
        self._serializer = JSONSerializer() if serializer is None else serializer
        a_serializer(self._serializer)
        chosen = MemoryStore() if store is None else store
        a_cache_store(chosen)
        watching = plain_observers(observers)
        self._backend = Backend(
            chosen,
            clock,
            part(named("prefix", prefix)),
            watching,
            timeout,
            lock_ttl=seconds("lock_ttl", lock_ttl),
            lock_wait=seconds("lock_wait", lock_wait),
            enabled=yes_or_no("enabled", enabled),
            credentials=(
                None if credentials is None else names_of_headers("credentials", credentials)
            ),
            caller=a_caller_key(caller),
        )

    @property
    def store(self) -> CacheStore:
        """The store that holds the values.

        It can be set after the cache is created. Routes and functions
        are decorated with the cache when their module is imported; set
        the store when the app starts, if its client can only be created
        then, and in tests, to start each test with an empty store.

        Values in the previous store stay there and are no longer read.
        A value that is being computed while the store is set may not be
        stored.

        Raises:
            TypeError: If it is set to a class instead of an instance, to
                something that is not a valid cache store, or to a store
                without locks once a lock has been asked for in this
                cache: by a function decorated with `lock=True`, or by a
                `get_or_set(lock=True)` call that has run. The cache then
                keeps the store it had.
        """
        return self._backend.store

    @store.setter
    def store(self, store: CacheStore) -> None:
        an_instance("store", store)
        a_cache_store(store)
        self._backend.store = store

    @property
    def clock(self) -> Clock | None:
        """The time source, or `None` when the store uses its own clock.

        It can be set after the cache is created, as a test does to
        control time in a cache that was created when its module was
        imported.

        Values in the store were written by the previous clock, so set a
        new [`store`][paceapi.cache.cache.Cache.store] with it.

        Raises:
            TypeError: If it is set to a class instead of an instance, or
                to something that has no `now`. The cache then keeps the
                clock it had.
        """
        return self._backend.clock

    @clock.setter
    def clock(self, clock: Clock | None) -> None:
        a_clock(clock)
        self._backend.clock = clock

    @property
    def enabled(self) -> bool:
        """Whether caching is enabled.

        It can be set at any time. Setting it inside a
        [`disabled`][paceapi.cache.cache.Cache.disabled] block takes effect
        when the block exits.
        """
        return self._backend.enabled

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._backend.switch.on = yes_or_no("enabled", enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Disable the cache for the duration of a `with` block.

        Intended for tests that do not exercise caching.

        - **Every task:** This cache is disabled for every task in the
          process, not only for the task that entered the block: every
          other task sees it disabled as well.
        - **Nesting:** Blocks can be nested and can overlap. The cache is
          enabled again when the last block exits, if it was enabled
          before.
        - **Not a decorator for `async` functions:** As a decorator on an
          `async` function, the block would exit before the function had
          run.
        """
        self._backend.switch.blocks += 1
        try:
            yield
        finally:
            self._backend.switch.blocks -= 1

    def namespace(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        name: str,
        *,
        ttl: float | None = None,
        client_ttl: float | None = None,
        serializer: Serializer | None = None,
        schema: int = 1,
        jitter: float | None = None,
        persistent: bool = False,
    ) -> Namespace:
        """Return a handle to a namespace.

        Calling it twice with the same name returns handles to the same
        namespace.

        Args:
            name: The namespace's name, such as `"user"`.
            ttl: The TTL in seconds for this namespace's values when the
                call sets none. Defaults to the cache's.
            client_ttl: Seconds a client may cache a response of this
                namespace, sent as `Cache-Control: max-age`, when the
                route sets none. Defaults to the cache's.
            serializer: The serializer that converts this namespace's
                values to bytes and back. Defaults to the cache's.
            schema: A version number to raise when the meaning of this
                namespace's values has changed and nothing else would
                detect it. Values stored under another number are misses,
                and are replaced as they are stored again. Every handle
                to the namespace must be given the same number.
            jitter: The maximum fraction of the TTL by which the TTL of a
                value computed in this namespace is randomly shortened.
                Defaults to the cache's.
            persistent: Whether this namespace's values are shared across
                releases, when the cache has a `release`. Use it for
                values that every release reads the same way, and that
                are worth more than a cold start on every deploy.

        Raises:
            TypeError: If the name is not a string, the TTL or
                `client_ttl` is not a number, the serializer is not a
                serializer, or the schema number is not an integer.
            ValueError: If the name is empty, the TTL is not greater than
                zero and finite, `client_ttl` is less than zero or not
                finite, or the jitter is not at least 0 and less than 1.
        """
        chosen = self._serializer if serializer is None else serializer
        a_serializer(chosen)
        how = Keeping(
            self._ttl if ttl is None else lifetime(ttl),
            chosen,
            whole("schema", schema),
            self._jitter if jitter is None else fraction("jitter", jitter),
            None if yes_or_no("persistent", persistent) else self._release,
            self._client_ttl if client_ttl is None else for_clients(client_ttl),
        )
        return Namespace(Handle(self._backend, named("namespace", name), None, how))

    async def invalidate(self) -> None:
        """Invalidate everything in this cache, in a single step.

        Nothing is removed from the store. Existing entries can no longer
        be read, and are replaced as values are stored again or expire by
        TTL.

        Raises:
            Exception: The store's error, if the invalidation failed.
        """
        done = await self._backend.replace(cache_token(self._backend.prefix), _ALL, "invalidate")
        self._backend.tell(_ALL, "invalidate" if done else "skip")

    async def drain(self) -> None:
        """Wait for every background refresh that is still running.

        A cached function with `stale=` or `refresh_after=` serves a value
        that is expiring and loads its replacement in the background,
        after the call has returned. Call this at app shutdown, so that
        those refreshes finish, and in tests, before asserting on their
        effects.
        """
        await self._backend.drain()

    async def purge(self) -> int:
        """Invalidate everything in this cache and remove it from the store.

        Removal only reclaims store memory: after `invalidate()` alone, no
        stale value can be read. A store with many values removes them
        incrementally.

        A store that cannot remove values by prefix, as `MemcachedStore`
        cannot, only invalidates: the values expire by their TTL. The cache
        logs a warning the first time.

        Returns:
            The number of values removed: 0 on a store that cannot remove
            values by prefix.

        Raises:
            Exception: The store's error, if the purge failed.
        """
        if not await self._backend.replace(cache_token(self._backend.prefix), _ALL, "purge"):
            self._backend.tell(_ALL, "skip")
            return 0
        removed = await self._backend.sweep(keys_under(self._backend.prefix), _ALL)
        self._backend.tell(_ALL, "purge")
        return removed

    async def purge_other_releases(self) -> int:
        """Remove every value that another release of your app cached.

        With `release=`, a release reads only the values it cached itself,
        and the values of a release that no longer runs stay in the store
        until their TTL. This removes them now. The values of this cache's
        own release stay, and so do those of `persistent=True` namespaces.
        A value cached with no release, before the cache was given one, is
        not told from those and stays as well. Nothing is invalidated.

        Call it once a rollout has finished: a release that is still
        running caches again what this removes. On a cache with no
        `release`, every release is another one.

        A store that cannot remove some of the values under a prefix, as
        `MemcachedStore` cannot, removes nothing: the values expire by
        their TTL. The cache logs a warning the first time.

        Returns:
            The number of values removed: 0 on a store that cannot remove
            them, and while the cache is off.

        Raises:
            Exception: The store's error, if the removal failed.
        """
        if not self._backend.enabled:
            self._backend.tell(_ALL, "skip")
            return 0
        another = partial(of_another_release, release=self._release)
        removed = await self._backend.sweep_if(keys_under(self._backend.prefix), another, _ALL)
        self._backend.tell(_ALL, "purge")
        return removed
