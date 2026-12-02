# Rate limiting with `fastapi-users`

Compose `paceapi` key dependencies directly with [fastapi-users](https://fastapi-users.github.io/fastapi-users/) `current_user()` dependencies:

```python
--8<-- "examples/fastapi_users.py:keys"
```

```python
--8<-- "examples/fastapi_users.py:routes"
```

## Key details

- **Single auth check per request:** FastAPI deduplicates `current_user` across the key dependency and endpoint; unauthenticated callers get `fastapi-users`'s `401` before any quota is consumed.
- **Stringify user IDs:** Format `f"user:{user.id}"` so UUID, integer, and string primary keys all work uniformly.
- **Mixed anonymous/authenticated routes:** Use `current_user(active=True, optional=True)` with [`first_of`][paceapi.keys.first_of] to fall back to `client_ip` for unauthenticated callers.
- **Auth routers (`/auth/register`, `/auth/login`):** Attach IP-based limits when calling `app.include_router(..., dependencies=[Depends(...)])`. Note that in `fastapi-users` 15, login accepts form data (not JSON), returns `400` on invalid credentials (use `failures={400}`), and shares a router with logout (handle requests without a username field gracefully).
- **Self-contained example:** [`examples/fastapi_users.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/fastapi_users.py) uses a lightweight stub matching `fastapi-users`'s `current_user(active=..., optional=...)` signature so it runs in CI without installing `fastapi-users`.
