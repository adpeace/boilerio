import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path

import httpx
import pytest

from boilerio import cached_resource
from boilerio.cached_resource import CachedResource, refresh_startup
from .http_helpers import Clock, FakeHttp, read_at


URL = 'https://scheduler/api/resource'


def parse_value(text):
    return json.loads(text)['value']


@pytest.fixture
def http():
    return FakeHttp()


def make_resource(http, parser=parse_value, params=None, client=None, **kwargs):
    resource = CachedResource(client or http.client(), URL, parser, params=params,
                              clock=Clock(), **kwargs)
    resource._load_backup()
    return resource


async def test_startup_refresh_keeps_backup_for_requests_unfinished_at_timeout(http, tmp_path, caplog):
    async def slow(request):
        await asyncio.sleep(10)
        return httpx.Response(200, text='{"value": "late"}')

    backup = tmp_path / 'slow'
    backup.write_text('{"value": "backup"}')
    http.get(URL, slow)
    http.get(URL + '/fast', json={'value': 'fast'})
    resources = [CachedResource(http.client(), URL, parse_value, cache_path=backup),
                 CachedResource(http.client(), URL + '/fast', parse_value)]
    await refresh_startup(resources, timeout=0.05)
    assert [resource.value for resource in resources] == ['backup', 'fast']
    assert f'Timed out refreshing {URL} at startup' in caplog.text


async def test_independent_startup_fetch_can_run_while_first_request_is_blocked(http):
    fast_started = asyncio.Event()

    async def first(request):
        await asyncio.wait_for(fast_started.wait(), 2)
        return httpx.Response(200, text='1')

    def second(request):
        fast_started.set()
        return httpx.Response(200, text='1')

    http.get(URL + '/first', first)
    http.get(URL + '/second', second)
    resources = [CachedResource(http.client(), URL + path, int) for path in ('/first', '/second')]
    await refresh_startup(resources, 3)
    assert [resource.value for resource in resources] == [1, 1]


@pytest.mark.parametrize('failure', [
    {'status_code': 500}, {'exc': httpx.ConnectTimeout('timeout')},
    {'text': 'invalid json'}, {'json': {}}, {'json': None},
])
async def test_failures_retain_valid_memory_and_disk_cache_and_delay_retry(http, tmp_path, failure):
    cache = tmp_path / 'resource'
    resource = make_resource(http, cache_path=cache, update_interval=timedelta(hours=1))
    http.get(URL, json={'value': 'original'})
    assert await read_at(resource, 0) == 'original'
    original_cache = cache.read_text()
    http.get(URL, **failure)
    assert await read_at(resource, 3599) == 'original'
    assert http.call_count == 1
    assert await read_at(resource, 3600) == 'original'
    assert http.call_count == 2
    assert cache.read_text() == original_cache
    assert await read_at(resource, 3659) == 'original'
    assert http.call_count == 2
    http.get(URL, json={'value': 'updated'})
    assert await read_at(resource, 3660) == 'updated'
    assert http.call_count == 3
    assert json.loads(cache.read_text()) == {'value': 'updated'}
    assert await read_at(resource, 7259) == 'updated'
    assert http.call_count == 3
    assert await read_at(resource, 7260) == 'updated'
    assert http.call_count == 4


@pytest.mark.parametrize('disk_text', [None, 'invalid json'])
async def test_no_valid_sources_returns_none_and_throttles_initial_failures(http, tmp_path, disk_text):
    cache = tmp_path / 'resource'
    if disk_text is not None:
        cache.write_text(disk_text)
    resource = make_resource(http, cache_path=cache)
    http.get(URL, status_code=503)
    assert await read_at(resource, 0) is None
    assert await read_at(resource, 59) is None
    assert http.call_count == 1
    assert await read_at(resource, 60) is None
    assert http.call_count == 2


async def test_restart_loads_disk_fallback_and_retries_before_normal_refresh(http, tmp_path):
    cache = tmp_path / 'resource'
    http.get(URL, json={'value': []})
    original = make_resource(http, cache_path=cache)
    assert await read_at(original, 10000) == []

    # A restart has a new monotonic clock and no in-memory value.
    restarted = make_resource(http, cache_path=cache, update_interval=timedelta(hours=1))
    http.get(URL, status_code=500)
    assert await read_at(restarted, 0) == []
    assert await read_at(restarted, 59) == []
    assert http.call_count == 2
    http.get(URL, json={'value': [1]})
    assert await read_at(restarted, 60) == [1]
    assert http.call_count == 3


async def test_invalid_online_response_uses_valid_disk_cache_without_overwriting_it(http, tmp_path):
    cache = tmp_path / 'resource'
    cache.write_text('{"value": "backup"}')
    resource = make_resource(http, cache_path=cache)
    http.get(URL, json={})
    assert await read_at(resource, 0) == 'backup'
    assert json.loads(cache.read_text()) == {'value': 'backup'}


async def test_unchanged_refresh_leaves_backup_file_untouched(http, tmp_path):
    cache = tmp_path / 'resource'
    resource = make_resource(http, parser=str, cache_path=cache)
    http.get(URL, text='same')
    assert await read_at(resource, 0) == 'same'
    os.utime(cache, (100, 100))
    inode = cache.stat().st_ino

    assert await read_at(resource, 60) == 'same'
    assert http.call_count == 2
    assert (cache.stat().st_ino, cache.stat().st_mtime) == (inode, 100)
    assert list(tmp_path.iterdir()) == [cache]

    http.get(URL, text='changed')
    assert await read_at(resource, 120) == 'changed'
    assert cache.read_text() == 'changed'
    assert cache.stat().st_mtime > 100


async def test_cache_write_failure_keeps_successful_value_and_normal_refresh(http, tmp_path):
    cache = tmp_path / 'missing-directory' / 'resource'
    resource = make_resource(http, cache_path=cache, update_interval=timedelta(hours=1))
    http.get(URL, json={'value': 0})
    assert await read_at(resource, 0) == 0
    assert await read_at(resource, 60) == 0
    assert http.call_count == 1
    assert not cache.exists()


async def test_client_auth_and_params_are_forwarded_without_disk_cache(http):
    resource = make_resource(http, parser=str, params={'q': 'London,UK'},
                             client=http.client(auth=('device', 'secret')))
    http.get(URL, text='raw text')
    assert await read_at(resource, 0) == 'raw text'
    assert http.last_request.headers['Authorization'].startswith('Basic ')
    assert http.last_request.url.params['q'] == 'London,UK'


async def test_transport_failure_does_not_log_query_credentials(http, caplog):
    resource = make_resource(http, parser=str, params={'apikey': 'private-key'})
    http.get(URL, exc=httpx.ConnectError(URL + '?apikey=private-key'))
    assert await read_at(resource, 0) is None
    assert URL in caplog.text
    assert 'ConnectError' in caplog.text
    assert 'private-key' not in caplog.text


async def test_failed_cache_replacement_preserves_old_backup(http, monkeypatch, tmp_path):
    cache = tmp_path / 'resource'
    cache.write_text('{"value": "backup"}')
    resource = make_resource(http, cache_path=cache)

    def cannot_replace(*args):
        raise OSError('replacement failed')

    monkeypatch.setattr(Path, 'replace', cannot_replace)
    http.get(URL, json={'value': 'new'})
    assert await read_at(resource, 0) == 'new'
    assert json.loads(cache.read_text()) == {'value': 'backup'}
    assert list(tmp_path.iterdir()) == [cache]


async def test_slow_refresh_returns_cached_value_and_completes_in_background(http):
    release = asyncio.Event()

    async def slow(request):
        await release.wait()
        return httpx.Response(200, text='{"value": "fresh"}')

    resource = make_resource(http)
    resource.value = 'stale'
    http.get(URL, slow)
    assert await resource.get(deadline=0.01) == 'stale'
    assert await resource.get() == 'stale'
    assert http.call_count == 1
    release.set()
    assert await resource.get(deadline=1) == 'fresh'


async def test_hung_request_is_abandoned_and_retried(http, monkeypatch, caplog):
    monkeypatch.setattr(cached_resource, 'FETCH_TIMEOUT_SECONDS', 0.01)

    async def hang(request):
        await asyncio.Event().wait()

    resource = make_resource(http)
    resource.value = 'cached'
    http.get(URL, hang)
    assert await read_at(resource, 0) == 'cached'
    assert 'timed out' in caplog.text
    http.get(URL, json={'value': 'fresh'})
    assert await read_at(resource, 59) == 'cached'
    assert await read_at(resource, 60) == 'fresh'
    assert http.call_count == 2


async def test_expired_startup_fetch_cannot_prevent_or_overwrite_runtime_refresh(http, tmp_path, caplog):
    cache = tmp_path / 'value'
    cache.write_text('"backup"')
    resource = CachedResource(http.client(), URL, json.loads,
                              cache_path=cache, clock=Clock())
    release, late_response_returned = asyncio.Event(), asyncio.Event()

    async def respond(request):
        if http.call_count > 1:
            return httpx.Response(200, json='runtime')
        await release.wait()
        late_response_returned.set()
        return httpx.Response(200, json='late startup')

    http.get(URL, respond)
    await refresh_startup([resource], 0.05)
    assert resource.value == 'backup'
    assert 'seconds ago' in caplog.text

    assert await resource.get(deadline=1) == 'runtime'
    release.set()
    await asyncio.sleep(0)
    assert not late_response_returned.is_set()
    assert resource.value == 'runtime'
    assert json.loads(cache.read_text()) == 'runtime'


async def test_next_refresh_is_due_one_interval_after_fetch_completes(http):
    clock = Clock()

    def respond(request):
        if http.call_count == 1:
            clock.value = 130  # The first fetch completes late.
        return httpx.Response(200, text='1')

    http.get(URL, respond)
    resource = CachedResource(http.client(), URL, int, clock=clock)

    assert await read_at(resource, 0) == 1
    assert await read_at(resource, 189) == 1
    assert http.call_count == 1
    await read_at(resource, 190)
    assert http.call_count == 2
