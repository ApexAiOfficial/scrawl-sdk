"""Response objects: dicts with attribute access, so new API fields appear without an SDK release."""

from __future__ import annotations

from typing import Any


class ScrawlObject(dict):
    """A JSON object from the API. ``result.markdown`` and ``result["markdown"]`` are the same value.

    An unknown attribute raises ``AttributeError`` (typos are not silently ``None``); use ``.get()`` for
    fields that may be absent. A field named like a dict method wins (``batch.items`` is the items).
    """

    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        # An API field wins over a dict method of the same name (batch ``items``, ``keys``...); the
        # methods stay available as ``dict.items(obj)``.
        if not name.startswith("_") and dict.__contains__(self, name):
            return dict.__getitem__(self, name)
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"{type(self).__name__} has no field {name!r}") from None

    def __dir__(self) -> list[str]:
        return sorted({*super().__dir__(), *dict.keys(self)})

    def __reduce_ex__(self, protocol: Any) -> tuple[Any, ...]:
        # copy, deepcopy and pickle: the default reduction calls ``self.items()``, which is a field on a batch.
        # ``dict(self)`` copies without calling any method, so nested objects stay ScrawlObjects.
        return (type(self), (dict(self),))

    def to_dict(self) -> dict[str, Any]:
        """A plain ``dict`` copy, nested objects included.

        Use it before ``json.dumps``: the encoder calls ``obj.items()``, and on a result with an ``items``
        field (every batch) that is the field, not the dict method.
        """
        return unwrap(self)


def _rebuilt(root: Any, mapping: type[dict]) -> Any:
    """A copy of ROOT with every dict made a MAPPING. A list of what is left, not recursion: answers can nest deeply."""
    left: list[tuple[Any, Any]] = []

    def copied(item: Any) -> Any:
        if not isinstance(item, (dict, list)):
            return item
        target: Any = mapping() if isinstance(item, dict) else []
        left.append((item, target))
        return target

    result = copied(root)
    while left:
        source, target = left.pop()
        if isinstance(source, dict):
            for key, item in dict.items(source):
                target[key] = copied(item)
        else:
            target.extend(copied(item) for item in source)
    return result


def wrap(value: Any) -> Any:
    """Turn JSON dicts into ``ScrawlObject`` at every depth (lists keep their items wrapped)."""
    return _rebuilt(value, ScrawlObject)


def unwrap(value: Any) -> Any:
    """The inverse of ``wrap``: plain dicts and lists all the way down."""
    return _rebuilt(value, dict)
