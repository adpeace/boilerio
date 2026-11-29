# Note that this file should probably be split into two along with
# separation of scheduler policy from the scheduler app.

from datetime import time, datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo
from configparser import RawConfigParser
from unittest.mock import AsyncMock, Mock, call

from .. import controller as controller_module
from ..backend import model
import pytest

from .http_helpers import Clock, FakeHttp, iterate_at
from ..weather import WEATHER_API_ENDPOINT


def make_controller(http, *args, **kwargs):
    return controller_module.AllZoneController(
        http.client(base_url='https://scheduler/api'), *args, clock=Clock(), **kwargs)


LONDON = ZoneInfo("Europe/London")


def instant(*args):
    return datetime(*args, tzinfo=timezone.utc)


EMPTY_SCHEDULE_RESPONSE = """{
   "schedule": {
       "0": [],
       "1": [],
       "2": [],
       "3": [],
       "4": [],
       "5": [],
       "6": []
   },
   "target_override": []
}"""

#
# Scheduler tests
#

@pytest.fixture
def http():
    return FakeHttp()


async def test_zones_wait_until_a_schedule_is_available(http):
    zone = Mock(iteration=AsyncMock())
    controller = make_controller(http, [zone], LONDON)
    http.get('https://scheduler/api/schedule', status_code=503)
    await iterate_at(controller, None, 0)
    zone.iteration.assert_not_called()

    http.get('https://scheduler/api/schedule', text=EMPTY_SCHEDULE_RESPONSE)
    await iterate_at(controller, None, 60)
    zone.iteration.assert_called_once_with(controller.scheduler, None, 60, 65)


async def test_invalid_schedule_refresh_keeps_last_policy_in_control(http):
    zone = Mock(iteration=AsyncMock())
    controller = make_controller(http, [zone], LONDON)
    http.get('https://scheduler/api/schedule', text=EMPTY_SCHEDULE_RESPONSE)
    await iterate_at(controller, None, 0)
    last_policy = controller.scheduler
    zone.reset_mock()

    http.get('https://scheduler/api/schedule', json={'schedule': None, 'target_override': []})
    await iterate_at(controller, None, 60)
    zone.iteration.assert_called_once_with(last_policy, None, 60, 65)


async def test_offline_schedule_startup_preserves_override_expiry(http, tmp_path):
    cache = tmp_path / 'schedule'
    cache.write_text(json.dumps({
        'schedule': {'0': [{'when': '00:00', 'zones': [{'zone': 1, 'temp': 18}]}]},
        'target_override': [{'zone': 1, 'temp': 23, 'until': '2026-11-02T12:00:00+00:00'}],
    }))
    zone = Mock(iteration=AsyncMock())
    controller = make_controller(http, [zone], LONDON, schedule_cache_path=cache)
    controller._schedule_resource.load_backup()
    http.get('https://scheduler/api/schedule', status_code=500)
    before = instant(2026, 11, 2, 11, 59, 59)
    await iterate_at(controller, before, 0)
    assert controller.scheduler.target(before, 1) == 23
    after = before + timedelta(seconds=1)
    await iterate_at(controller, after, 1)
    assert controller.scheduler.target(after, 1) == 18
    assert http.call_count == 1
    zone.iteration.assert_called_with(controller.scheduler, after, 1, 1 + controller.FETCH_WAIT_SECONDS)


#
# Scheduler policy tests
#

@pytest.mark.parametrize('temperature', ['bad', True, float('nan'), float('inf')])
def test_invalid_schedule_temperature_is_rejected_before_control(temperature):
    payload = {'schedule': {'0': [{'when': '00:00', 'zones': [{'zone': 1, 'temp': temperature}]}]},
               'target_override': []}
    with pytest.raises(ValueError, match='finite temperature'):
        controller_module.SchedulerTemperaturePolicy.from_json(json.dumps(payload), LONDON)

def test_from_json_one_override():
    """Check JSON parsing for simple configuration with one override."""

    schedule_json_one_override = """{
        "schedule": { "0": [], "1": [], "2": [], "3": [], "4": [], "5": [],
                      "6": [] },
        "target_override": [
            {"zone": 1, "temp": 22, "until": "2018-10-10T10:10:00+00:00"}
        ]
    }"""
    schedule = controller_module.SchedulerTemperaturePolicy.from_json(
        schedule_json_one_override, LONDON)
    assert schedule.target(instant(2018, 1, 1, 0, 0), 1) == 22
    assert schedule.target(instant(2018, 1, 1, 0, 0), 2) == None

def test_from_json_simple_schedule():
    """Check JSON parsing for simple configuration with one override."""

    schedule_json_one_override = """{
        "schedule": { "0": [{
                        "when": "10:00",
                        "zones": [{ "temp": 19, "zone": 1 }]
                        }],
                      "1": [{
                        "when": "10:00",
                        "zones": [{"temp": 20, "zone": 1 }]
                        }],
                      "2": [], "3": [], "4": [], "5": [], "6": [] },
        "target_override": []
    }"""
    schedule = controller_module.SchedulerTemperaturePolicy.from_json(
        schedule_json_one_override, LONDON)
    # Monday at 11:00 should be 19
    assert schedule.target(instant(2018, 12, 3, 11, 0), 1) == 19
    # Tuesday at 11:00 should be 20
    assert schedule.target(instant(2018, 12, 4, 11, 0), 1) == 20

def test_empty_day_carries_forward_last_entry():
    """Carry-forward behaviour for empty days.

    Check that a day with no entries gets the entry from the
    previous day carried forward as a midnight-tomorrow event."""
    schedule = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([
            (0, time(12, 0), 1, 20),
            (2, time(0, 0), 1, 22)]),
        [], LONDON)

    tuesday_midnight = instant(2017, 1, 3, 0, 0)
    tuesday_midday = instant(2017, 1, 3, 12, 0)
    wednesday_midday = instant(2017, 1, 4, 12, 0)
    thursday_midday = instant(2017, 1, 4, 12, 0)
    monday_early = instant(2017, 1, 2, 11, 59)
    monday_late = instant(2017, 1, 2, 12, 1)

    assert schedule.target(tuesday_midnight, 1) == 20
    assert schedule.target(tuesday_midday, 1) == 20
    assert schedule.target(wednesday_midday, 1) == 22
    assert schedule.target(thursday_midday, 1) == 22
    assert schedule.target(monday_early, 1) == 22
    assert schedule.target(monday_late, 1) == 20

def test_zones_dont_interfere():
    """Check target when two zones change simultaneously/"""
    schedule = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([
            (0, time(12, 0), 1, 20),
            (0, time(12, 0), 2, 22)]),
        [], LONDON)

    monday = instant(2017, 1, 2, 1, 0)

    assert schedule.target(monday, 1) == 20
    assert schedule.target(monday, 2) == 22

def test_zones_changing_simultaneously():
    schedule_json_changing_simultaneously = """{
        "schedule": { "0": [{
                        "when": "10:00",
                        "zones": [{ "temp": 19, "zone": 1 }]
                        }, {
                        "when": "11:00",
                        "zones": [{"temp": 20, "zone": 2 }]
                        }, {
                        "when": "12:00",
                        "zones": [{"temp": 15, "zone": 1 },
                                  {"temp": 16, "zone": 2 }]
                        }],
                      "1": [], "2": [], "3": [], "4": [], "5": [], "6": [] },
        "target_override": []
    }"""
    schedule = controller_module.SchedulerTemperaturePolicy.from_json(
        schedule_json_changing_simultaneously, LONDON)

    # Monday at 10:30 should be 19 in zone 1
    assert schedule.target(instant(2018, 12, 3, 10, 30), 1) == 19
    # Monday at 12:30 should be 20 in zone 2
    assert schedule.target(instant(2018, 12, 3, 11, 30), 2) == 20
    # Monday at 13:30 should be 15 and 16 respectively in zones 1 and 2
    assert schedule.target(instant(2018, 12, 3, 12, 30), 1) == 15
    assert schedule.target(instant(2018, 12, 3, 12, 30), 2) == 16

def test_no_schedule_returns_no_target():
    """Check no target returned if schedule and override are empty."""
    schedule = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([]), None, LONDON)
    assert schedule.target(instant(2017, 1, 1, 0, 0), 1) == None

def test_scheduler_from_json_empty_schedule():
    """Check policy creation from JSON with empty schedule."""
    controller_module.SchedulerTemperaturePolicy.from_json(
        EMPTY_SCHEDULE_RESPONSE, LONDON)


@pytest.mark.parametrize('before,after', [
    ('2026-01-05T06:59:00+00:00', '2026-01-05T07:00:00+00:00'),
    ('2026-07-06T05:59:00+00:00', '2026-07-06T06:00:00+00:00'),
])
def test_weekly_schedule_stays_at_seven_local(before, after):
    policy = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([(0, time(7), 1, 20), (0, time(22), 1, 15)]), [],
        ZoneInfo('Europe/London'))
    assert policy.target(datetime.fromisoformat(before), 1) == 15
    assert policy.target(datetime.fromisoformat(after), 1) == 20


def test_spring_gap_and_repeated_autumn_hour_follow_local_clock():
    policy = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([(6, time(0), 1, 15), (6, time(1, 30), 1, 20)]), [],
        ZoneInfo('Europe/London'))
    for instant, expected in [
        ('2026-03-29T00:59:59+00:00', 15), ('2026-03-29T01:00:00+00:00', 20),
        ('2026-10-25T00:30:00+00:00', 20), ('2026-10-25T01:00:00+00:00', 15),
        ('2026-10-25T01:30:00+00:00', 20),
    ]:
        assert policy.target(datetime.fromisoformat(instant), 1) == expected


def test_override_expiry_is_instant_based_and_retains_seconds():
    end = datetime.fromisoformat('2026-10-25T01:30:20.123456+00:00')
    override = model.TargetOverride(end, 23, 1)
    policy = controller_module.SchedulerTemperaturePolicy.from_json(
        json.dumps({'schedule': {}, 'target_override': [override.to_dict()]}),
        ZoneInfo('Europe/London'))
    assert policy.target(end - timedelta(microseconds=1), 1) == 23
    assert not policy.target_overridden(end, 1)
    # Both occurrences of 01:30 London are distinguished.
    assert policy.target_overridden(datetime.fromisoformat('2026-10-25T01:30:30+01:00'), 1)
    assert not policy.target_overridden(datetime.fromisoformat('2026-10-25T01:30:30+00:00'), 1)


def test_override_expiry_with_shared_named_timezone_during_repeated_hour():
    zone = ZoneInfo('Europe/London')
    end = datetime(2026, 10, 25, 1, 45, tzinfo=zone, fold=0)
    now = datetime(2026, 10, 25, 1, 15, tzinfo=zone, fold=1)
    policy = controller_module.SchedulerTemperaturePolicy(
        model.FullSchedule([]), [model.TargetOverride(end, 23, 1)], zone)
    # The first 01:45 has already passed by the second 01:15.
    assert not policy.target_overridden(now, 1)
    assert policy.target(now, 1) is None


async def test_build_controller_pairs_each_zone_with_its_own_sensor(http, tmp_path):
    base = 'http://scheduler'
    http.get(base + '/system', json={'timezone': 'UTC'})
    http.get(base + '/sensor/', json=[{'sensor_id': 2, 'locator': 'sensors/2'},
                                      {'sensor_id': 3, 'locator': 'sensors/3'}])
    http.get(base + '/zones', json=[
        {'zone_id': 1, 'name': 'A', 'boiler_relay': '0x1', 'sensor_id': 3},
        {'zone_id': 2, 'name': 'B', 'boiler_relay': '0x2', 'sensor_id': 2}])
    http.get(base + '/schedule', status_code=503)
    http.get(base + '/zones/1/gradients', status_code=503)
    http.get(base + '/zones/2/gradients', status_code=503)
    http.get(WEATHER_API_ENDPOINT, status_code=503)
    conf = RawConfigParser()
    conf.read_dict({'heating': {'demand_request_topic': 'demand'},
                    'weather': {'apikey': 'key', 'location': 'London,UK'}})
    mqtt = Mock()
    # No cached state is available, so startup refreshes are allowed to fail.
    controller, sensors = await controller_module.build_controller(
        conf, http.client(base_url=base), http.client(), mqtt,
        cache_dir=tmp_path, startup_timeout=1, clock=Clock())

    zone1, zone2 = controller.zone_controllers
    assert (zone1._sensor, zone2._sensor) == (sensors[3], sensors[2])
    assert sorted(c.args[0] for c in mqtt.message_callback_add.call_args_list) == [
        'sensors/2', 'sensors/3']
    assert zone1._gradient_resource.cache_path == tmp_path / 'gradients-1'
    assert zone2._gradient_resource.cache_path == tmp_path / 'gradients-2'


def test_mqtt_connect_subscribes_to_every_sensor_unless_connection_failed():
    sensors = {2: Mock(locator='sensors/2'), 3: Mock(locator='sensors/3')}
    client = Mock()
    controller_module.mqtt_on_connect(client, {'sensors': sensors}, None,
                                      Mock(is_failure=False), None)
    assert client.subscribe.call_args_list == [call('sensors/2'), call('sensors/3')]

    client = Mock()
    controller_module.mqtt_on_connect(client, {'sensors': sensors}, None,
                                      Mock(is_failure=True), None)
    client.subscribe.assert_not_called()
