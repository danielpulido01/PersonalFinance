---
name: pattern-iterator
description: Implement the Iterator pattern (traverse a collection, tree or paged source without exposing its structure). Use when asked for Iterator, or for custom traversal, streaming or hiding pagination from callers.
---

# Iterator

Move traversal logic out of callers and into an object that yields one element at a time, hiding how the elements are stored or fetched.

## Use it when
- Callers duplicate paging, tree-walking or chunking logic.
- The data is too large to load at once.
- One structure needs several traversal orders.

## Prefer something simpler when
- The data is already a list or dict: iterate over it directly.
- Python and TypeScript have the pattern built in. Write a generator (`yield`, `function*`, `async function*`) and avoid hand-written `__next__` classes.

## Steps
1. Decide the element type and the order guarantee.
2. Write a generator that hides pages, stacks or cursors and yields elements.
3. Return a fresh iterator for each traversal. On a collection class, implement `__iter__` as a generator.
4. Provide named methods for other orders (`depth_first()`).
5. Define the behaviour for an empty source, an error midway and early exit. Hold resources in a `with` block inside the generator.
6. Replace the loops in callers.

## Example
```python
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import islice


@dataclass(frozen=True)
class Page:
    items: tuple[str, ...]
    next_cursor: str | None


class PagedCollection:
    """Iterable: each loop starts a new traversal and fetches lazily."""

    def __init__(self, fetch: Callable[[str | None], Page]) -> None:
        self._fetch = fetch

    def __iter__(self) -> Iterator[str]:
        cursor: str | None = None
        while True:
            page = self._fetch(cursor)
            yield from page.items
            if page.next_cursor is None:
                return
            if page.next_cursor == cursor:
                raise RuntimeError("pagination cursor did not advance")
            cursor = page.next_cursor


pages = {None: Page(("a", "b"), "p2"), "p2": Page((), "p3"), "p3": Page(("c",), None)}
fetched: list[str | None] = []


def fetch(cursor: str | None) -> Page:
    fetched.append(cursor)
    return pages[cursor]


items = PagedCollection(fetch)
assert list(islice(items, 2)) == ["a", "b"]
assert fetched == [None]  # later pages were not requested
assert list(items) == ["a", "b", "c"]
assert list(items) == ["a", "b", "c"]  # reusable
```

## Pitfalls
- Returning a generator where callers iterate twice. The second loop is silently empty.
- Changing the collection during iteration.
- Generator bodies run lazily, so argument checks inside them fire late. Validate in a normal function that returns the generator.

## Done when
- Callers use `for` and know nothing of cursors, pages or nodes.
- Tests cover empty, single, multiple pages with an empty one, early exit and a second pass.

## In this repo
`_records` in `backend/app/ingestion/adapters/csv_adapter.py` streams rows with a generator.

Reference: https://refactoring.guru/design-patterns/iterator
