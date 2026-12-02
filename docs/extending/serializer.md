# A serializer of your own

A cache keeps bytes. A serializer turns a value into bytes and back. paceapi
has one for JSON, which gives a value back as the type you declared for it,
a model as the model and a `Decimal` as a `Decimal`, and one for pickle. One
of your own is a class with a name and three methods.

## What the JSON serializer keeps, in fewer bytes

```python
--8<-- "examples/serializer_compressed.py:serializer"
```

It is given to a cache, for every namespace, or to one namespace:

```python
--8<-- "examples/serializer_compressed.py:namespace"
```

The whole file is
[`examples/serializer_compressed.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/serializer_compressed.py).

What it makes is not text. A Redis client made with `decode_responses=True`
hands back text, and through one a cache can keep plain JSON and nothing
like this: see
[Where values are kept](../learn/caching/first-steps.md#where-values-are-kept).

## The three things kept with every value

With each value a cache keeps the serializer's **name**, the **fingerprint**
of the type the value was declared with, and the namespace's `schema` number.
A value is read back only by a serializer of the same name, for a type with
the same fingerprint, under the same number. Anything else is a miss, and
the next value that is kept takes its place.

That is why nothing has to be cleared when you change how values are kept:

- **Change the serializer**, and what the old one kept is a miss. It is never
  handed to the new one's `loads`.
- **Change a model**, and its fingerprint changes with it, if the serializer
  can tell. The JSON serializer can, and the example hands the question on to
  it. A serializer that cannot tell types apart gives the same text for all
  of them, and relies on the `schema` number: see
  [Deploys and schema changes](../learn/caching/deploys.md).

So give a serializer a name of its own, and a new one if you change what its
bytes mean.

## The rules

They are set out on [`Serializer`][paceapi.cache.serializers.Serializer]:

- **`fingerprint` is asked for on every read and every write.** Work it out
  once for each type and remember it.
- **`dumps` raises `TypeError`** for a value it cannot write, or one that is
  not of the declared type. That reaches whoever asked for the value to be
  kept: it is a mistake in the program, not in the cache.
- **`loads` raises `ValueError`** for bytes that are not a value of the
  declared type. A cache takes that for a miss, as the ordinary thing it is
  when something has changed. Anything else it raises is a miss as well, and
  is told to the cache's observers as an error and logged.
- **The type can be something that is not a class.** `kind` is whatever was
  given as `type=`: `list[Order]` is as likely as `Order`, and `None` when no
  type was declared.

!!! warning "What `loads` runs"

    A serializer reads whatever is in the store. If reading can run code, as
    unpickling does, then whoever can write to the store can run code in your
    app. Use such a format only with a store that nothing you do not trust can
    write to.
