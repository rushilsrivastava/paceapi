# A token budget for an LLM endpoint

What a reply from a language model costs is known only once it has been
written. A meter lets a request in while its caller has anything left of the
budget, and counts what the reply used afterwards.

The budget belongs to a customer the app has looked up:

```python
--8<-- "examples/token_budget.py:key"
```

```python
--8<-- "examples/token_budget.py:route"
```

And the limiter uses a token bucket, so that a customer who goes over pays the
debt back before being let in again:

```python
--8<-- "examples/token_budget.py:limiter"
```

## A streamed reply

When the reply is streamed, what it cost is known only as it is sent:

```python
--8<-- "examples/token_budget.py:stream"
```

The charge is in a `finally`, so that a caller who hangs up part of the way
through pays for what was sent, and not for nothing. When a caller hangs up,
the server may cancel the task that is streaming the reply. A charge is counted
all the same: it is for work already done, so it is carried through even if
whoever made it is cancelled while the store is being asked.

## What to know

- **A caller can go over the budget.** The last request before it runs out may
  cost more than is left, and requests in flight together are all let in. What
  they use is counted all the same. To cap how many requests are let in, put
  an ordinary limit on the route as well.
- **Use a token bucket for a budget.** A window forgets a debt when the window
  has passed, however deep it was. See
  [Counting what matters](../learn/rate-limiting/counting.md#a-cost-you-only-know-afterwards).
- **Charge when the cost is known.** A request that fails before it is
  charged costs its caller nothing, so charge for work that was done even if
  the request then fails, as the streamed reply does.
- **Key the budget on a caller you have checked.** Keyed on whatever a header
  says, every made-up value is a new caller with a full budget.
- **Give the budget a scope.** A limit or a meter with no `scope` counts for
  each route apart, which is right for "five searches a minute" and wrong for
  a budget: a customer who had spent it on one route would have another on
  the next. The scope is what makes it one.
- **The headers show the balance on the way in**, before this request's cost.

The whole app is in
[`examples/token_budget.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/token_budget.py).
