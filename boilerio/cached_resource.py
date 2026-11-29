"""HTTP resource caches, persistent backups, and startup refreshes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import Any, Generic, TypeAlias, TypeVar

import httpx


logger = logging.getLogger(__name__)

T = TypeVar('T')
CachePath: TypeAlias = str | os.PathLike[str]
QueryParams: TypeAlias = Mapping[str, str | int | float | None]

# httpx timeouts apply to each connect or read, so also bound the whole request.
FETCH_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class FetchRequest(Generic[T]):
    """An HTTP GET request, the client that sends it, and the parser for its response text."""

    client: httpx.AsyncClient
    url: str
    parser: Callable[[str], T]
    params: QueryParams | None = None


@dataclass(frozen=True)
class FetchResult(Generic[T]):
    """A parsed HTTP response and its original text; failures have no text."""

    value: T | None = None
    text: str | None = None

    @property
    def success(self) -> bool:
        return self.text is not None


async def fetch(request: FetchRequest[T]) -> FetchResult[T]:
    """Fetch and parse an HTTP response without updating any cache."""
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            response = await request.client.get(request.url, params=request.params)
        if response.status_code == 200:
            return FetchResult(request.parser(response.text), response.text)
        logger.error("Couldn't retrieve %s (status %d)", request.url, response.status_code)
    except TimeoutError:
        logger.error("Couldn't retrieve %s: timed out", request.url)
    except httpx.HTTPError as error:
        # Request exception messages can include credential-bearing query strings.
        logger.error("Couldn't retrieve %s: %s", request.url, type(error).__name__)
    except Exception as error:
        logger.error("Couldn't parse %s: %s", request.url, error)
    return FetchResult()


def log_backup_file_age(path: CachePath) -> None:
    """Log the path and age of a backup in use."""
    try:
        age = max(0, time.time() - Path(path).stat().st_mtime)
        logger.warning('Using backup %s (%.0f seconds old)', path, age)
    except OSError:
        logger.warning('Using backup %s (age unavailable)', path)


def write_backup(path: CachePath, text: str) -> None:
    """Write text to a backup file atomically."""
    path = Path(path)
    pending: Path | None = None
    try:
        with NamedTemporaryFile(mode='w', dir=path.parent, prefix=path.name + '.',
                                delete=False) as backup:
            pending = Path(backup.name)
            backup.write(text)
        pending.replace(path)
    except OSError as error:
        logger.warning('Unable to write backup %s: %s', path, error)
    finally:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError as error:
                logger.warning('Unable to remove temporary backup %s: %s', pending, error)


class CachedResource(Generic[T]):
    """A parsed HTTP resource with background refreshes and a disk fallback."""

    def __init__(self, request: FetchRequest[T], cache_path: CachePath | None = None,
                 update_interval: timedelta = timedelta(minutes=1),
                 retry_interval: timedelta = timedelta(minutes=1),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.request = request
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.update_interval = update_interval.total_seconds()
        self.retry_interval = retry_interval.total_seconds()
        self.clock = clock
        self.value: T | None = None
        self._next_attempt: float | None = None
        self._refresh: asyncio.Task[None] | None = None

    def accept(self, result: FetchResult[T]) -> None:
        """Apply a fetch result to the cache and schedule the next refresh or retry."""
        self._next_attempt = self.clock() + (
            self.update_interval if result.success else self.retry_interval)
        if result.success:
            self.value = result.value
            if self.cache_path is not None:
                write_backup(self.cache_path, result.text)

    def load_backup(self) -> None:
        """Read the disk backup if no value is available; missing or unusable backups are ignored."""
        if self.value is None and self.cache_path is not None:
            try:
                self.value = self.request.parser(self.cache_path.read_text())
                log_backup_file_age(self.cache_path)
            except (OSError, ValueError, KeyError, TypeError) as error:
                logger.warning("Couldn't load backup %s: %s", self.cache_path, error)

    async def _run_refresh(self) -> None:
        try:
            self.accept(await fetch(self.request))
        finally:
            self._refresh = None

    def latest(self) -> T | None:
        """Return the cached value without waiting, starting a background refresh when due."""
        if self._refresh is None and (self._next_attempt is None or self.clock() >= self._next_attempt):
            self._refresh = asyncio.create_task(self._run_refresh())
        return self.value

    async def get(self, deadline: float | None = None) -> T | None:
        """Return the latest value, waiting for a due refresh until the deadline in clock seconds.

        Return the cached value on failure or when the wait expires; an
        unfinished refresh continues in the background.
        """
        self.latest()
        if self._refresh is not None and deadline is not None:
            await asyncio.wait((self._refresh,), timeout=max(0, deadline - self.clock()))
        return self.value


async def refresh_startup(resources: Collection[CachedResource[Any]], timeout: float) -> None:
    """Initialize resource caches concurrently from fetches completed within timeout, or disk backups."""
    async def refresh(resource: CachedResource[Any]) -> None:
        try:
            async with asyncio.timeout(timeout):
                resource.accept(await fetch(resource.request))
        except TimeoutError:
            logger.warning('Timed out refreshing %s at startup', resource.request.url)
        resource.load_backup()

    await asyncio.gather(*(refresh(resource) for resource in resources))
