"""The controller assembled from startup data, running against a fake backend."""

import asyncio
from configparser import RawConfigParser
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from boilerio import controller as controller_module, startup, zones
from boilerio.weather import WEATHER_API_ENDPOINT
from .http_helpers import Clock, FakeHttp, read_at


URL = 'http://scheduler'
MONDAY = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


def schedule(target):
    return {'schedule': {'0': [{'when': '00:00', 'zones': [{'zone': 1, 'temp': target}]}]},
            'target_override': []}


def configuration(timezone, sensor_id, relay):
    return {
        'system': {'timezone': timezone},
        'sensors': [{'sensor_id': sensor_id, 'locator': f'sensors/{sensor_id}'}],
        'zones': [{'zone_id': 1, 'name': 'Room', 'boiler_relay': relay, 'sensor_id': sensor_id}],
    }


def serve_configuration(http, config):
    for path, key in (('/system', 'system'), ('/sensor/', 'sensors'), ('/zones', 'zones')):
        http.get(URL + path, json=config[key])


def serve_weather(http, temperature):
    http.get(WEATHER_API_ENDPOINT, json={'main': {'temp': temperature, 'humidity': 70},
                                         'sys': {'sunrise': 0, 'sunset': 0}})


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def online(http):
    serve_configuration(http, configuration('Europe/London', 2, '0x1'))
    http.get(URL + '/schedule', json=schedule(22))
    http.get(URL + '/zones/1/gradients', json=[{'delta': 10, 'gradient': 1}])
    serve_weather(http, 5)
    return http


async def build_controller(http, cache_dir, mqtt=None, clock=None, **kwargs):
    conf = RawConfigParser()
    conf.read_dict({'heating': {'demand_request_topic': 'demand'},
                    'weather': {'apikey': 'key', 'location': 'London,UK'}})
    return await controller_module.build_controller(
        conf, http.client(base_url=URL), http.client(), mqtt or Mock(),
        cache_dir=cache_dir, clock=clock or Clock(), **kwargs)


def report_temperature(sensor, temperature):
    sensor.handle_message(SimpleNamespace(
        topic=sensor.locator, payload=json.dumps({'temperature': temperature, 'humidity': 70})))


async def test_scheduler_starts_with_online_schedule_gradients_and_weather(tmp_path, online):
    (tmp_path / 'schedule').write_text(json.dumps(schedule(16)))
    mqtt = Mock()
    controller, _ = await build_controller(online, tmp_path, mqtt)
    zone = controller.zone_controllers[0]

    assert controller._schedule_resource.value.target(MONDAY, 1) == 22
    assert zone._gradient_resource.value == [{'delta': 10, 'gradient': 1}]
    assert zone.weather._resource.value.temperature == 5
    mqtt.publish.assert_not_called()


async def test_scheduler_refreshes_startup_weather_after_twenty_minutes(tmp_path, online):
    controller, _ = await build_controller(online, tmp_path)
    resource = controller.zone_controllers[0].weather._resource
    serve_weather(online, 10)

    assert (await read_at(resource, 1199)).temperature == 5
    assert (await read_at(resource, 1200)).temperature == 10


async def test_configuration_and_schedule_share_the_startup_deadline(tmp_path, online):
    clock = Clock()
    (tmp_path / 'schedule').write_text(json.dumps(schedule(16)))

    def system(request):
        clock.value = 0.25  # The configuration fetch used most of the 0.3s startup budget.
        return httpx.Response(200, json=configuration('Europe/London', 2, '0x1')['system'])

    async def slow_schedule(request):
        await asyncio.sleep(0.15)  # Longer than the remaining budget, shorter than the whole.
        return httpx.Response(200, json=schedule(22))

    online.get(URL + '/system', system)
    online.get(URL + '/schedule', slow_schedule)
    controller, _ = await build_controller(online, tmp_path, clock=clock, startup_timeout=0.3)

    assert controller._schedule_resource.value.target(MONDAY, 1) == 16
    assert json.loads((tmp_path / 'schedule').read_text()) == schedule(16)
    assert controller.zone_controllers[0]._gradient_resource.value is not None


async def test_startup_without_online_or_cached_configuration_fails_before_control(http, tmp_path):
    mqtt = Mock()
    with pytest.raises(startup.ConfigurationUnavailable):
        await build_controller(http, tmp_path, mqtt)
    mqtt.publish.assert_not_called()


async def test_schedule_gradients_and_weather_share_one_iteration_deadline(monkeypatch, tmp_path, online):
    clock = Clock()
    controller, _ = await build_controller(online, tmp_path, clock=clock)
    zone = controller.zone_controllers[0]
    clock.value = 100
    deadlines = {}

    async def read_schedule(deadline=None):
        deadlines['schedule'] = deadline
        clock.value += 3
        return controller._schedule_resource.value

    async def read_gradients(deadline=None):
        deadlines['gradients'] = deadline
        clock.value += 1

    async def read_weather(deadline=None):
        deadlines['weather'] = deadline

    monkeypatch.setattr(controller._schedule_resource, 'get', read_schedule)
    monkeypatch.setattr(zone._gradient_resource, 'get', read_gradients)
    monkeypatch.setattr(zone.weather, 'get_weather', read_weather)
    monkeypatch.setattr(zone, 'report_updated_state', lambda tick: None)
    await controller.iteration(MONDAY, 100)
    assert deadlines == {'schedule': 105, 'gradients': 105, 'weather': 105}


async def test_sensor_upload_and_heat_demand_continue_while_fetches_are_blocked(
        monkeypatch, tmp_path, online):
    clock, mqtt = Clock(), Mock()
    controller, sensors = await build_controller(online, tmp_path, mqtt, clock)
    clock.value = 3601  # Every resource is due for refresh.
    monkeypatch.setattr(controller, 'FETCH_WAIT_SECONDS', 0)
    release, uploaded = asyncio.Event(), asyncio.Event()

    def block(url):
        started = asyncio.Event()

        async def blocked(request):
            started.set()
            await release.wait()
            return httpx.Response(503)

        online.get(url, blocked)
        return started

    schedule_started = block(URL + '/schedule')
    gradients_started = block(URL + '/zones/1/gradients')
    block(WEATHER_API_ENDPOINT)

    def post(request):
        if json.loads(request.content)['metric_type'] == 'temperature':
            uploaded.set()
        return httpx.Response(200)

    online.post(URL + '/sensor/2/readings', post)
    try:
        await controller.iteration(MONDAY, clock())
        await asyncio.wait_for(schedule_started.wait(), 1)
        await asyncio.wait_for(gradients_started.wait(), 1)
        report_temperature(sensors[2], 18)
        await asyncio.wait_for(uploaded.wait(), 1)
        await controller.iteration(MONDAY, clock())
        assert json.loads(mqtt.publish.call_args.args[1])['command'] == 'O'
    finally:
        release.set()
        refreshes = [resource._refresh for resource in (
            controller._schedule_resource, controller.zone_controllers[0]._gradient_resource,
            controller.zone_controllers[0].weather._resource) if resource._refresh]
        await asyncio.gather(*refreshes)


async def test_reverting_to_last_ack_while_upload_is_pending_reports_the_reversion(http):
    sensor = SimpleNamespace(reading=SimpleNamespace(temperature=18))
    weather = Mock(get_weather=AsyncMock(return_value=None))
    controller = zones.ZoneController(SimpleNamespace(zone_id=1), sensor,
                                      Mock(target=20, is_heating=False), http.client(base_url=URL),
                                      weather, clock=Clock())
    policy = Mock(target=Mock(return_value=20), target_overridden=Mock(return_value=False))
    sent = []
    posting, proceed = asyncio.Event(), asyncio.Event()
    proceed.set()

    async def post(request):
        sent.append(json.loads(request.content)['current_temp'])
        posting.set()
        await proceed.wait()
        return httpx.Response(200)

    async def iterate(tick):
        await controller.iteration(policy, MONDAY, tick)

    async def settle():
        if controller._report is not None:
            await controller._report

    http.post(URL + '/zones/1/reported_state', post)
    await iterate(0)
    await settle()
    await iterate(1)
    await settle()
    assert sent == [18]

    proceed.clear()
    posting.clear()
    sensor.reading.temperature = 19
    await iterate(2)
    await asyncio.wait_for(posting.wait(), 1)
    sensor.reading.temperature = 18  # Back to the acknowledged value while 19 is in flight.
    await iterate(3)
    assert sent == [18, 19]
    proceed.set()
    await settle()

    await iterate(4)
    await settle()
    await iterate(5)
    await settle()
    assert sent == [18, 19, 18]
    assert controller._report is None
