"""Startup configuration: validation, online loading, and snapshot fallback."""

import asyncio
import importlib
import json
import os

import httpx
import pytest

from boilerio import startup
from .http_helpers import FakeHttp


URL = 'http://scheduler'


def configuration(timezone, sensor_id, relay):
    return {
        'system': {'timezone': timezone},
        'sensors': [{'sensor_id': sensor_id, 'locator': f'sensors/{sensor_id}'}],
        'zones': [{'zone_id': 1, 'name': 'Room', 'boiler_relay': relay, 'sensor_id': sensor_id}],
    }


def serve_configuration(http, config):
    for path, key in (('/system', 'system'), ('/sensor/', 'sensors'), ('/zones', 'zones')):
        http.get(URL + path, json=config[key])


@pytest.fixture
def http():
    return FakeHttp()


SENSOR = {'sensor_id': 2, 'locator': 'sensors/2'}
ZONE = {'zone_id': 1, 'name': 'Room', 'boiler_relay': '0x1', 'sensor_id': 2}


@pytest.mark.parametrize('sensors', [
    {}, [SENSOR, SENSOR], [{**SENSOR, 'locator': ''}], [{**SENSOR, 'sensor_id': '2'}],
], ids=['not a list', 'duplicate id', 'empty locator', 'string id'])
def test_invalid_sensors_are_rejected(sensors):
    with pytest.raises((ValueError, KeyError)):
        startup.parse_sensors(sensors)


@pytest.mark.parametrize('zones', [
    {}, [ZONE, ZONE], [{**ZONE, 'boiler_relay': 'relay'}], [{**ZONE, 'name': None}],
], ids=['not a list', 'duplicate id', 'invalid relay', 'missing name'])
def test_invalid_zones_are_rejected(zones):
    with pytest.raises(ValueError):
        startup.parse_zones(zones)


@pytest.mark.parametrize('failure', ['missing zones', 'unmatched sensor'])
async def test_unusable_online_configuration_preserves_whole_snapshot_and_its_age(
        http, tmp_path, failure):
    path = tmp_path / 'configuration'
    original = json.dumps(configuration('UTC', 3, '0x2'))
    path.write_text(original)
    os.utime(path, (100, 100))
    online_config = configuration('Europe/London', 2, '0x1')
    if failure == 'unmatched sensor':
        online_config['zones'][0]['sensor_id'] = 99
    serve_configuration(http, online_config)
    if failure == 'missing zones':
        http.get(URL + '/zones', status_code=503)

    restored = await startup.load_configuration(http.client(base_url=URL), 3, path)
    assert restored.timezone.key == 'UTC'
    assert restored.zones[0].sensor_id == 3
    assert set(restored.sensors) == {3}
    assert path.read_text() == original
    assert path.stat().st_mtime == 100


async def test_offline_boot_loads_entire_latest_online_configuration(http, tmp_path):
    path = tmp_path / 'configuration'
    path.write_text(json.dumps(configuration('UTC', 3, '0x2')))
    serve_configuration(http, configuration('Europe/London', 2, '0x1'))
    await startup.load_configuration(http.client(base_url=URL), 3, path)

    http.routes.clear()
    restored = await startup.load_configuration(http.client(base_url=URL), 3, path)
    assert restored.timezone.key == 'Europe/London'
    zone, = restored.zones
    assert (zone.zone_id, zone.name, zone.boiler_relay, zone.sensor_id) == (1, 'Room', '0x1', 2)
    assert set(restored.sensors) == {2}
    assert restored.sensors[2].locator == 'sensors/2'


async def test_slow_online_configuration_falls_back_to_unchanged_snapshot(http, tmp_path, caplog):
    path = tmp_path / 'configuration'
    serve_configuration(http, configuration('Europe/London', 2, '0x1'))
    await startup.load_configuration(http.client(base_url=URL), 3, path)
    snapshot = path.read_text()

    async def slow(request):
        await asyncio.sleep(10)
        return httpx.Response(200, json=[])

    serve_configuration(http, configuration('Europe/Paris', 3, '0x2'))
    http.get(URL + '/zones', slow)
    restored = await startup.load_configuration(http.client(base_url=URL), 0.05, path)
    assert restored.timezone.key == 'Europe/London'
    assert path.read_text() == snapshot
    assert 'Timed out loading online configuration' in caplog.text


@pytest.mark.parametrize('invalid_part', ['timezone', 'missing system', 'sensor reference'])
async def test_invalid_snapshot_cannot_supply_partial_startup_configuration(http, tmp_path, invalid_part):
    path = tmp_path / 'configuration'
    data = configuration('Europe/London', 2, '0x1')
    if invalid_part == 'timezone':
        data['system']['timezone'] = 'Invalid/Zone'
    elif invalid_part == 'missing system':
        del data['system']
    else:
        data['zones'][0]['sensor_id'] = 3
    path.write_text(json.dumps(data))
    http.get(URL + '/system', json={'timezone': 'UTC'})  # Everything else is unavailable.
    with pytest.raises(startup.ConfigurationUnavailable):
        await startup.load_configuration(http.client(base_url=URL), 3, path)


@pytest.mark.parametrize('daemon, run', [('controller', 'run'), ('monitor', 'run_monitor')])
def test_daemon_exits_with_message_when_no_configuration_is_available(monkeypatch, caplog, daemon, run):
    module = importlib.import_module(f'boilerio.{daemon}')

    async def unavailable(conf):
        raise startup.ConfigurationUnavailable('No valid startup configuration')

    monkeypatch.setattr(module.config, 'load_config', lambda: None)
    monkeypatch.setattr(module, run, unavailable)
    with pytest.raises(SystemExit) as exit:
        module.main()
    assert exit.value.code == 1
    assert 'No valid startup configuration' in caplog.text
