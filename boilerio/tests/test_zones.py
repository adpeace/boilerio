import json

import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock
from datetime import timedelta, datetime

from boilerio import zones
from boilerio.weather import WeatherReading
from boilerio.thermostat import Thermostat
from boilerio.tempsensor import SensorReading
from types import SimpleNamespace
from datetime import timezone
from .http_helpers import Clock, FakeHttp

BASE = 'https://scheduler/api'


@pytest.fixture
def http():
    return FakeHttp()


def make_weather(reading=WeatherReading(5, 76, 0, 0)):
    weather = MagicMock()
    weather.get_weather = AsyncMock(return_value=reading)
    return weather


def make_policy(target=20):
    policy = MagicMock()
    policy.target.return_value = target
    policy.target_overridden.return_value = False
    return policy


def make_controller(http, thermostat, weather, sensor=None, zone_id=2, clock=None, **kwargs):
    return zones.ZoneController(
        MagicMock(zone_id=zone_id), sensor or MagicMock(), thermostat,
        http.client(base_url=BASE), weather, clock=clock or Clock(), **kwargs)


async def iterate_at(controller, policy, now, tick):
    """Iterate at tick, then wait for any state report it started."""
    controller.clock.value = tick
    await controller.iteration(policy, now, tick, tick + 5)
    if controller._report is not None:
        await controller._report


def last_body(http):
    return json.loads(http.last_request.content)


def test_time_to_target_returns_None_until_initialized(http):
    sensor = MagicMock()
    thermostat = MagicMock()
    thermostat.target = 20
    thermostat.is_heating = True
    sensor.reading = None

    zc = make_controller(http, thermostat, make_weather(), sensor)

    # There is no gradient table or last recorded temperature:
    assert zc.get_time_to_target(WeatherReading(5, 76, 0, 0)) is None

    sensor.reading = MagicMock()
    sensor.reading.temperature = 15.0
    sensor.reading.relative_humidity = 60.0
    sensor.reading.when = datetime.now()

    # Still no gradient table: should return None:
    assert zc.get_time_to_target(WeatherReading(5, 76, 0, 0)) is None

    # Now set a gradient table and check the correct value is used:
    # XXX shouldn't be setting the gradient table directly...
    gradient_table = [{'delta': 5.0, 'gradient': 1.0}]
    zc.gradient_table = gradient_table
    assert zc.get_time_to_target(WeatherReading(5, 76, 0, 0)) == timedelta(hours=5)


@pytest.mark.parametrize('outside, expected_hours', [
    pytest.param(5, 2.5, id='middle row (delta 10, gradient 2)'),
    pytest.param(12, 5, id='first row (delta 5, gradient 1)'),
    pytest.param(-10, 1, id='last row (delta 20, gradient 5)'),
])
def test_time_to_target_uses_gradient_with_nearest_delta(http, outside, expected_hours):
    sensor = MagicMock()
    sensor.reading.temperature = 15
    thermostat = MagicMock(target=20, is_heating=True)
    zc = make_controller(http, thermostat, make_weather(), sensor)
    zc.gradient_table = [{'delta': 20, 'gradient': 5}, {'delta': 5, 'gradient': 1},
                         {'delta': 10, 'gradient': 2}]
    # The temperature must rise by 5 degrees at the chosen gradient.
    assert zc.get_time_to_target(WeatherReading(outside, 76, 0, 0)) == timedelta(hours=expected_hours)


async def test_iteration_reports_changed_estimate_using_one_weather_fetch(http):
    thermostat = MagicMock(target=20, is_heating=True)
    sensor = MagicMock()
    sensor.reading.temperature = 15
    weather = make_weather()
    controller = make_controller(http, thermostat, weather, sensor)
    policy = make_policy()
    url = BASE + '/zones/2/'
    reports = lambda: [r for r in http.requests if r.method == 'POST']

    http.get(url + 'gradients', json=[{'delta': 10, 'gradient': 1}])
    http.post(url + 'reported_state', status_code=200)
    await iterate_at(controller, policy, None, 0)
    assert last_body(http)['time_to_target'] == 18000
    assert weather.get_weather.call_count == 1

    # A new gradient changes only the estimate, which must trigger a report.
    http.get(url + 'gradients', json=[{'delta': 10, 'gradient': 2}])
    await iterate_at(controller, policy, None, 3600)
    assert len(reports()) == 2
    assert last_body(http)['time_to_target'] == 9000
    assert weather.get_weather.call_count == 2

    await iterate_at(controller, policy, None, 3601)
    assert len(reports()) == 2
    assert weather.get_weather.call_count == 3

    thermostat.is_heating = False
    await iterate_at(controller, policy, None, 3602)
    assert len(reports()) == 3
    assert last_body(http)['time_to_target'] is None
    assert weather.get_weather.call_count == 4


async def test_missing_weather_clears_estimates_and_keeps_thermostat_running(http):
    thermostat = MagicMock(target=20, is_heating=True)
    controller = make_controller(http, thermostat, make_weather(None), MagicMock(reading=None))
    controller.reported_state.update(current_outside_temp=5, time_to_target=18000)

    http.get(BASE + '/zones/2/gradients', json=[])
    http.post(BASE + '/zones/2/reported_state', status_code=200)
    await iterate_at(controller, make_policy(), None, 0)

    thermostat.interval_elapsed.assert_called_once_with(0)
    assert last_body(http)['current_outside_temp'] is None
    assert last_body(http)['time_to_target'] is None


@pytest.mark.parametrize('failure', [
    pytest.param({'exc': httpx.ReadTimeout('timed out')}, id='timeout'),
    pytest.param({'status_code': 503}, id='unavailable'),
])
async def test_failed_zone_upload_retries_latest_state_one_minute_after_completion(http, failure):
    clock = Clock()
    sensor = MagicMock()
    sensor.reading.temperature = 17
    thermostat = MagicMock(target=20, is_heating=False)
    controller = make_controller(http, thermostat, make_weather(None), sensor, clock=clock)
    policy = make_policy()
    url = BASE + '/zones/2/reported_state'
    http.get(BASE + '/zones/2/gradients', json=[])
    http.post(url, **failure)

    # The upload fails at 130, so the retry is due at 190.
    await controller.iteration(policy, None, 0, 5)
    clock.value = 130
    await controller._report
    assert http.call_count == 2

    sensor.reading.temperature = 18
    await iterate_at(controller, policy, None, 189)
    thermostat.interval_elapsed.assert_called_with(189)
    assert http.call_count == 2

    http.post(url, status_code=200)
    await iterate_at(controller, policy, None, 190)
    assert http.call_count == 3
    assert last_body(http)['current_temp'] == 18
    assert controller._next_state_report_attempt is None
    await iterate_at(controller, policy, None, 191)
    assert http.call_count == 3

    sensor.reading.temperature = 19
    await iterate_at(controller, policy, None, 192)
    assert http.call_count == 4
    assert last_body(http)['current_temp'] == 19


@pytest.mark.parametrize('gradient', [0, -1, float('nan'), float('inf')])
async def test_unusable_heating_gradient_disables_eta_without_stopping_control(http, gradient):
    boiler = MagicMock()
    sensor = SimpleNamespace(reading=SensorReading(datetime.now(timezone.utc), 15, 70, 0))
    thermostat = Thermostat(boiler, sensor)
    controller = zones.ZoneController(SimpleNamespace(zone_id=1), sensor, thermostat,
                                      http.client(base_url='http://scheduler'),
                                      make_weather(WeatherReading(5, 70, 0, 0)), clock=Clock())
    controller._gradient_resource.value = [{'delta': 10, 'gradient': gradient}]
    http.get('http://scheduler/zones/1/gradients', status_code=500)
    http.post('http://scheduler/zones/1/reported_state', status_code=200)
    await iterate_at(controller, make_policy(), None, 0)
    boiler.on.assert_called_once()
    assert last_body(http)['time_to_target'] is None


async def test_report_follows_schedule_target_and_thermostat_state(http):
    boiler = MagicMock()
    sensor = SimpleNamespace(reading=SensorReading(datetime.now(timezone.utc), 15, 70, 0))
    controller = zones.ZoneController(SimpleNamespace(zone_id=1), sensor, Thermostat(boiler, sensor),
                                      http.client(base_url='http://scheduler'),
                                      make_weather(None), clock=Clock())
    http.get('http://scheduler/zones/1/gradients', json=[])
    http.post('http://scheduler/zones/1/reported_state', status_code=200)

    await iterate_at(controller, make_policy(20), None, 0)
    assert (last_body(http)['target'], last_body(http)['state'],
            last_body(http)['dutycycle']) == (20, Thermostat.MODE_ON, 1)

    await iterate_at(controller, make_policy(10), None, 1)
    assert (last_body(http)['target'], last_body(http)['state'],
            last_body(http)['dutycycle']) == (10, Thermostat.MODE_OFF, 0)
