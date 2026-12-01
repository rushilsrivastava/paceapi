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

## What to know

- **A caller can go over the budget.** The last request before it runs out may
  cost more than is left, and requests in flight together are all let in. What
  they use is counted all the same. To cap how many requests can be in flight,
  put an ordinary limit on the route as well.
- **Use a token bucket for a budget.** A window forgets a debt when the window
  has passed, however deep it was. See
  [Counting what matters](../learn/rate-limiting/counting.md#a-cost-you-only-know-afterwards).
- **Charge when the cost is known.** For a streamed reply that is after the
  last chunk, inside the generator that streams it. A request that fails before
  it is charged costs its caller nothing.
- **Key the budget on a caller you have checked.** Keyed on whatever a header
  says, every made-up value is a new caller with a full budget.
- **The headers show the balance on the way in**, before this request's cost.

The whole app is in
[`examples/token_budget.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/token_budget.py).
