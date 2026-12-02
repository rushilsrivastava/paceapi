# Login throttling

Protect a login endpoint against brute-force and credential-stuffing attacks without penalizing legitimate sign-ins by layering three limits:

1. **Overall attempt cap per IP:** bounds concurrent bursts (since failure limits are only charged after execution).
2. **Failed attempts per `(account, IP)`:** locks out password guessing against a specific account from one IP without locking out the legitimate user elsewhere.
3. **Failed attempts per IP:** catches password spraying (trying one password across many accounts).

```python
--8<-- "examples/login_attempts.py:key"
```

```python
--8<-- "examples/login_attempts.py:route"
```

## Production considerations

- **Key trade-offs:**
    - `(account, IP)` prevents attackers from locking out legitimate users remotely while limiting per-IP guessing to 5 tries per account.
    - IP-only failure limits catch spraying, though shared office NATs share the 30/hour ceiling—tune for your traffic profile.
    - Account-only failure limits (omitted here) stop distributed guessing but enable denial-of-service lockouts against known usernames.
- **Normalize usernames identically in key and lookup:** Use the same normalization helper for both, otherwise Unicode/case variants yield fresh allowances. If your DB lookup uses looser matching, perform the lookup in the key dependency and key on the canonical user ID.
- **Match body parameter names:** FastAPI parses the JSON body once and shares it between `account_at_ip` and the endpoint only when both parameters share the exact name (`credentials`). Different names cause FastAPI to expect two bodies and return `422`.
- **Store visibility:** Usernames appear in bucket keys inside your store for the duration of the window.
- **Restrict `failures={401}`:** Avoid counting `422` validation errors or `500` server errors against users. Place the limits *before* any dependency that raises `401` (see [FastAPI dependency visibility](../learn/rate-limiting/counting.md#fastapi-dependency-visibility)).
- **Proxies and multi-worker deployments:** Configure `ClientIP(trusted_proxies=...)` behind load balancers ([Keys](../learn/rate-limiting/keys.md)) and `RedisStore` across multiple workers ([Stores](../learn/rate-limiting/stores.md)).

Full source: [`examples/login_attempts.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/login_attempts.py).

## Apps with custom exceptions

`count="failures"` observes the exception the endpoint raises, before any exception handler maps it to a status. A login that raises an app-defined exception (answered `401` by a handler) is seen as `500`, so `failures={401}` never counts it. Charge a meter where the failure is known instead, and keep the overall per-IP attempt cap: a meter charges after the check, so concurrent guesses all pass its entry check.

```python
--8<-- "examples/login_own_errors.py:route"
```

Full source: [`examples/login_own_errors.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/login_own_errors.py).
