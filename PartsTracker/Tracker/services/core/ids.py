"""Rows found by id, whichever form the id arrives in.

A model's id is a UUID; one from a request or JSON is a string. A dict keyed by
`row.id` and looked up with request ids finds nothing — every row of the Control
Center's bulk hold and clear read "not found" (shop-floor hunt 2026-12-08). `by_id`
keys by the string form and takes either.
"""
from __future__ import annotations


class IdMap(dict):
    """{str(id): row}; get / [] / in accept a UUID or its string."""

    def __getitem__(self, key):
        return super().__getitem__(str(key))

    def get(self, key, default=None):
        return super().get(str(key), default)

    def __contains__(self, key):
        return super().__contains__(str(key))


def by_id(rows) -> IdMap:
    return IdMap((str(r.pk), r) for r in rows)
