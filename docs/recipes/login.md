# A login throttle

A login form should let people sign in as often as they like, and slow down
whoever is guessing passwords. Two limits do that between them: one counts only
the attempts that fail, and an ordinary one caps how many attempts an address
can make at all.

Wrong guesses are counted for an account and an address together:

```python
--8<-- "examples/login_attempts.py:key"
```

```python
--8<-- "examples/login_attempts.py:route"
```

After five wrong passwords for one account from one address, that address gets
a 429 for that account until the fifteen minutes are up, right password or not.
Other accounts from the same address, and the same account from anywhere else,
are untouched.

## What to know

- **The limit on failures is not a cap on its own.** A request is let in
  before anyone knows whether it will fail, so guesses sent at the same moment
  are all let in, and counted afterwards. The ordinary limit in front is what
  caps them. [Counting what matters](../learn/rate-limiting/counting.md#only-the-requests-that-failed)
  explains why.
- **Counting by account and address is a choice.** By address alone, five wrong
  guesses lock out everyone behind an office's address. By account alone,
  anyone can lock an account's owner out by guessing at it. By both, a guesser
  spread over many addresses gets five tries from each. If that matters, add a
  third limit on the account alone with a much higher number, and decide
  whether a locked account is a price you accept.
- **The key reads the request's body**, which FastAPI reads once and hands to
  the key and the endpoint alike. The longest length on `username` matters: a
  key is stored for as long as its limit lasts, and without one a made-up name
  could be of any size.
- **Name the failures.** With `failures={401}`, a request that could not be
  read (a 422) or an error of your own (a 500) is not held against the caller.
- **The limit has to run before whatever raises the 401.** Here that is the
  endpoint. If a dependency checks the password, list the limit before it. See
  [what a limit on a FastAPI route can see](../learn/rate-limiting/counting.md#what-a-limit-on-a-fastapi-route-can-see).
- **Behind a proxy, the address is the proxy's** unless you say which proxies
  to trust. See [Keys](../learn/rate-limiting/keys.md).
- **With more than one process, use a shared store**, or each process counts
  five of its own. See [Stores](../learn/rate-limiting/stores.md).

The whole app is in
[`examples/login_attempts.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/login_attempts.py).
