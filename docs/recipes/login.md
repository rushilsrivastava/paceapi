# A login throttle

A login form should let people sign in as often as they like, and slow down
whoever is guessing passwords. Three limits do that between them. One caps how
many attempts an address can make at all. The other two count only the
attempts that fail: for an account and an address together, and for an address
whatever the account.

```python
--8<-- "examples/login_attempts.py:key"
```

```python
--8<-- "examples/login_attempts.py:route"
```

After five wrong passwords for one account from one address, that address gets
a 429 for that account, right password or not, until a guess fits again.
`Retry-After` says when. Other accounts from the same address, and the same
account from anywhere else, are untouched. After thirty wrong passwords from
one address in an hour, for whichever accounts, that address gets a 429 for
every login.

## What to know

- **The limits on failures are not a cap on their own.** A request is let in
  before anyone knows whether it will fail, so guesses sent at the same moment
  are all let in, and counted afterwards. The ordinary limit in front is what
  caps them. [Counting what matters](../learn/rate-limiting/counting.md#only-the-requests-that-failed)
  explains why.
- **What to count by is a choice, and each answer has a price.**
    - *An account and an address together* leaves a guesser five tries at an
      account from each address they have.
    - *An address alone* catches one password tried on many accounts, which
      never uses up any one account's five. It also turns away everyone behind
      an office's address once thirty of them, between them, have mistyped in
      an hour. Choose the number for the addresses you serve.
    - *An account alone*, which the example leaves out, stops a guesser who
      has many addresses, and lets anyone lock an account's owner out by
      guessing at it.
- **Fold a name for the count exactly as you look it up.** The example uses
  one function for both. If your lookup takes more spellings for one account
  than the key does, such as accents, full-width letters or another Unicode
  form, each spelling is five fresh guesses at that account. Where the lookup
  is looser than any rule you can write down, have the key do the lookup and
  count by the account it found.
- **The key reads the request's body**, which FastAPI reads once and hands to
  the key and the endpoint alike. Both have to call it by the same name,
  `credentials` here. With two names FastAPI expects two bodies, and every
  login is a 422.
- **Usernames end up in your store.** A key is part of a bucket's name, and
  can be read there by anyone who can read the store, for as long as the limit
  lasts.
- **Name the failures.** With `failures={401}`, a request that could not be
  read (a 422) or an error of your own (a 500) is not held against the caller.
  A body that is not JSON at all is turned away by FastAPI before any limit on
  the route runs, so none of the three counts it.
- **The failure has to be raised as the status it is.** A limit that counts
  failures sees what is raised, before any handler of yours has answered it.
  If your login raises an error of its own and a handler makes the 401, the
  limit sees a 500, and `failures={401}` counts nothing. Count it where it is
  known instead, with a meter:

    ```python
    --8<-- "examples/login_own_errors.py:route"
    ```

- **The limits have to run before whatever raises the 401.** Here that is the
  endpoint. If a dependency checks the password, list the limits before it. See
  [what a limit on a FastAPI route can see](../learn/rate-limiting/counting.md#what-a-limit-on-a-fastapi-route-can-see).
- **Behind a proxy, the address is the proxy's** unless you say which proxies
  to trust. See [Keys](../learn/rate-limiting/keys.md).
- **With more than one process, use a shared store**, or each process keeps a
  count of its own. See [Stores](../learn/rate-limiting/stores.md).

The whole app is in
[`examples/login_attempts.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/login_attempts.py).
