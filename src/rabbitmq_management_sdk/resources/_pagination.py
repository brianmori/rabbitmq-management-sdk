"""Internal consistency checks for sequential management listings."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from rabbitmq_management_sdk.exceptions import MalformedResponseError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rabbitmq_management_sdk.resources.base import Page


class _PageMetadata(Protocol):
    @property
    def page(self) -> int: ...

    @property
    def page_count(self) -> int: ...

    @property
    def page_size(self) -> int: ...

    @property
    def total_count(self) -> int: ...

    @property
    def filtered_count(self) -> int: ...

    @property
    def item_count(self) -> int: ...


class _ListedResource(Protocol):
    @property
    def vhost(self) -> str: ...

    @property
    def name(self) -> str: ...


def _page_metadata_issue(first: _PageMetadata, current: _PageMetadata, requested: int, page_size: int) -> str | None:
    """Check one page against the request and the first page's listing counts."""
    if current.page != requested:
        return f"Unexpected page number {current.page}"
    if (
        current.page_size <= 0
        or current.page_size != page_size
        or current.page_count != (first.filtered_count + page_size - 1) // page_size
        or current.total_count != first.total_count
        or current.filtered_count != first.filtered_count
        or current.total_count < current.filtered_count
        or current.filtered_count < 0
    ):
        return "Inconsistent pagination metadata"
    remaining = max(0, first.filtered_count - (requested - 1) * page_size)
    if current.item_count != min(page_size, remaining):
        return "Inconsistent item count"
    return None


def _iter_resource_pages[T: _ListedResource](
    fetch_page: Callable[[int], Page[T]], *, path: str, page_size: int
) -> Iterator[Page[T]]:
    """Read and validate all pages in request order, even for an empty listing."""
    first = fetch_page(1)
    seen: set[tuple[str, str]] = set()
    for requested in range(1, max(1, first.page_count) + 1):
        page = first if requested == 1 else fetch_page(requested)
        if issue := _page_metadata_issue(first, page, requested, page_size):
            raise MalformedResponseError(f"{issue} for {path} page {requested}")
        if len(page.items) != page.item_count:
            raise MalformedResponseError(f"Inconsistent item count for {path} page {requested}")
        for item in page.items:
            identity = (item.vhost, item.name)
            if identity in seen:
                raise MalformedResponseError(f"Duplicate resource identities in {path} page {requested}")
            seen.add(identity)
        yield page

    if len(seen) != first.filtered_count:
        raise MalformedResponseError(f"Incomplete pagination evidence for {path}")
