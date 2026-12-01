# Limits with fastapi-users

[fastapi-users](https://fastapi-users.github.io/fastapi-users/) gives an app a
dependency that returns the signed-in user. A key that depends on it counts
each user's requests, whatever address they come from:

```python
--8<-- "examples/fastapi_users.py:keys"
```

```python
--8<-- "examples/fastapi_users.py:routes"
```

## What to know

- **The example runs on a stand-in.** fastapi-users is not installed where
  this code is tested, so a small class with the same `current_user(active=...,
  optional=...)` takes its place. The lines shown are the ones you would write
  with the library itself.
- **Signing in is checked once.** FastAPI resolves a dependency once for each
  request, so the key and the endpoint are handed the same user.
- **A request from nobody is answered by fastapi-users**, with its 401, before
  the limit counts anything.
- **Make the id text.** It is a UUID with one database and something else with
  another, and an f-string is right for both.
- **For routes that work signed in or not**, ask for an optional user and let
  [`first_of`][paceapi.keys.first_of] fall back to the address. A caller who
  signs in then leaves the allowance they shared with everyone at that address
  for one of their own.
- **The routers fastapi-users gives you**, for signing in and registering, are
  included like any other. A limit on them goes in
  `app.include_router(..., dependencies=[Depends(limit)])`, counted by address,
  since nobody is signed in yet.
- **Its sign-in route is not the one in the [login recipe](login.md).** In
  fastapi-users 15 it takes a form and not JSON, answers a wrong password with
  a 400 and not a 401, and shares its router with the route that signs out. So
  a throttle on it reads the username from the form, counts `failures={400}`,
  and has to allow for a request that carries no username.

The whole app is in
[`examples/fastapi_users.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/fastapi_users.py).
