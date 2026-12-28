"""What session records and the registry share: reading one back, and holding it."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import MISSING, fields, replace
from functools import cache
from pathlib import Path
from typing import Any, get_origin, get_type_hints

_types = cache(get_type_hints)


def checked(record: Any) -> Any:
    """`record`, as read from a file, with nothing in it of the wrong type.

    localghost wrote that file, but it may since have been edited or damaged, or
    be a later version's. A field that has a default gets it back. For any other
    this raises a TypeError, which says what the file holds there.
    """
    types = _types(type(record))
    defaults = {}
    for field in fields(record):
        value = getattr(record, field.name)
        if _fits(value, types[field.name]):
            continue
        if field.default is MISSING:
            raise TypeError(f"{field.name} can't be {json.dumps(value)}")
        defaults[field.name] = field.default
    return replace(record, **defaults)


def _fits(value: object, declared: Any) -> bool:
    if get_origin(declared) is tuple:
        # JSON has only lists. Every one of these is of strings.
        return isinstance(value, (list, tuple)) and all(
            isinstance(item, str) for item in value
        )
    return isinstance(value, dict if get_origin(declared) is dict else declared)


@contextmanager
def holding(path: Path, *, wait: bool = True) -> Iterator[None]:
    """Hold a lock file; without `wait`, BlockingIOError if somebody else does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            try:
                current = path.stat().st_ino == os.fstat(handle.fileno()).st_ino
            except FileNotFoundError:
                current = False
            if not current:
                # Its last holder removed it while this waited.
                continue
            yield
            return
