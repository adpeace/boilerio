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
class FetchResult(Generic[T]):
    """A parsed HTTP response and the original text it was parsed from."""

    value: T
    text: str


async def fetch(client: httpx.AsyncClient, url: str, parser: Callable[[str], T],
                params: QueryParams | None = None) -> FetchResult[T] | None:
    """Fetch and parse an HTTP response, returning None on any failure."""
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            response = await client.get(url, params=params)
        if response.status_code == 200:
            return FetchResult(parser(response.text), response.text)
        logger.error("Couldn't retrieve %s (status %d)", url, response.status_code)
    except TimeoutError:
        logger.error("Couldn't retrieve %s: timed out", url)
    except httpx.HTTPError as error:
        # Request exception messages can include credential-bearing query strings.
        logger.error("Couldn't retrieve %s: %s", url, type(error).__name__)
    except Exception as error:
        logger.error("Couldn't parse %s: %s", url, error)
    return None


def log_backup_file_age(path: CachePath) -> None:
    """Log the path of a backup in use and how long ago its content last changed."""
    try:
        age = max(0, time.time() - Path(path).stat().st_mtime)
        logger.warning('Using backup %s (last changed %.0f seconds ago)', path, age)
    except OSError:
        logger.warning('Using backup %s (age unavailable)', path)


def write_backup(path: CachePath, text: str) -> None:
    """Write text to a backup file atomically, unless it already holds that text.

    Skipping unchanged writes spares SD cards from rewriting backups that
    are refreshed every minute but rarely change.
    """
    path = Path(path)
    try:
        if path.read_text() == text:
            return
    except (OSError, UnicodeDecodeError):
        pass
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
    """A parsed HTTP resource with background refreshes and a disk fallback.

    Call initialize() once at startup, then get() or latest() to read it.
    """

    RETRY_INTERVAL_SECONDS = 60

    def __init__(self, client: httpx.AsyncClient, url: str, parser: Callable[[str], T], *,
                 params: QueryParams | None = None, cache_path: CachePath | None = None,
                 update_interval: timedelta = timedelta(minutes=1),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.client, self.url, self.parser, self.params = client, url, parser, params
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.update_interval = update_interval.total_seconds()
        self.clock = clock
        self.value: T | None = None
        self._next_attempt: float | None = None
        self._refresh: asyncio.Task[None] | None = None

    async def initialize(self, timeout: float) -> None:
        """Fetch the resource within timeout seconds, or else load its disk backup."""
        try:
            async with asyncio.timeout(timeout):
                await self._fetch()
        except TimeoutError:
            logger.warning('Timed out refreshing %s at startup', self.url)
        if self.value is None:
            self._load_backup()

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

    async def _fetch(self) -> None:
        result = await fetch(self.client, self.url, self.parser, self.params)
        self._next_attempt = self.clock() + (
            self.update_interval if result else self.RETRY_INTERVAL_SECONDS)
        if result:
            self.value = result.value
            if self.cache_path is not None:
                write_backup(self.cache_path, result.text)

    async def _run_refresh(self) -> None:
        try:
            await self._fetch()
        finally:
            self._refresh = None

    def _load_backup(self) -> None:
        if self.cache_path is not None:
            try:
                self.value = self.parser(self.cache_path.read_text())
                log_backup_file_age(self.cache_path)
            except (OSError, ValueError, KeyError, TypeError) as error:
                logger.warning("Couldn't load backup %s: %s", self.cache_path, error)


async def refresh_startup(resources: Collection[CachedResource[Any]], timeout: float) -> None:
    """Initialize resources concurrently, sharing one startup timeout."""
    await asyncio.gather(*(resource.initialize(timeout) for resource in resources))
