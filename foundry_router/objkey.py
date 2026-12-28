"""A cache key for an object that no other object of the process ever gets.

`id()` is no such key: a collected object's id is given to the next one, so a new database was
taken for one whose tables were made already (v0.181.312, v0.181.375)."""
from __future__ import annotations

import itertools

_next = itertools.count(1)
_NAME = "_foundry_object_key"


def key_of(obj) -> int:
    """The same number for the same object; an object that takes no attributes raises."""
    return vars(obj).setdefault(_NAME, next(_next))          # one step, so two threads agree
