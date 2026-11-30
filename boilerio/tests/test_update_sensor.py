from ..update_sensor import TempSensorUpdater
from .. import tempsensor
from ..tempsensor import EmonTHSensor
import asyncio
from unittest.mock import MagicMock
from datetime import datetime
import httpx
import json
import pytest
from .http_helpers import FakeHttp

@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def updater(http):
    return TempSensorUpdater(http.client(base_url='http://foo'))


async def test_sensor_upload_keeps_offset_and_microseconds(http, updater):
    when = datetime.fromisoformat('2026-07-01T12:34:56.123456+01:00')
    http.post('http://foo/sensor/1/readings', status_code=200)
    await updater._publish_updated_value(1, 'temperature', when, 20)
    assert json.loads(http.last_request.content)['when'] == '2026-07-01T12:34:56.123456+01:00'


def report(sensor, **changes):
    data = {'temperature': '18.59', 'humidity': '67.8', 'battery': '1.2', **changes}
    sensor.handle_message(MagicMock(topic=sensor.locator, payload=json.dumps(data)))


def bodies(http):
    return [json.loads(request.content) for request in http.requests]


async def test_unchanged_reports_make_no_api_calls_until_fifteen_minutes(monkeypatch, http, updater):
    tick = [0]
    monkeypatch.setattr(tempsensor.time, 'monotonic', lambda: tick[0])
    sensor = EmonTHSensor(5, 'emon_sensors/emonth5')
    updater.add_sensor(sensor)
    http.post('http://foo/sensor/5/readings', status_code=200)

    async def report_at(seconds, **changes):
        tick[0] = seconds
        report(sensor, **changes)
        await updater.uploads.wait_idle()

    await report_at(0)
    await report_at(60)
    await report_at(899)
    assert http.call_count == 3
    await report_at(900)
    await report_at(901, battery='1.1')
    await report_at(902, battery='1.1')

    sent = bodies(http)
    assert [body['metric_type'] for body in sent] == [
        'temperature', 'humidity', 'battery_voltage',
        'temperature', 'humidity', 'battery_voltage', 'battery_voltage',
    ]
    assert sent[-2]['value'] == 1.2
    assert sent[-1]['value'] == 1.1
    assert datetime.fromisoformat(sent[-1]['when']).utcoffset().total_seconds() == 0


async def test_only_changed_metrics_are_uploaded(http, updater):
    sensor = EmonTHSensor(5, 'emon_sensors/emonth5')
    updater.add_sensor(sensor)
    http.post('http://foo/sensor/5/readings', status_code=200)
    for changes in ({}, {'temperature': '19'}, {'temperature': '19', 'humidity': '68'},
                    {'temperature': '19', 'humidity': '68', 'battery': '1.1'},
                    {'temperature': '19', 'humidity': '68', 'battery': '1.1'}):
        report(sensor, **changes)
        await updater.uploads.wait_idle()
    assert [body['metric_type'] for body in bodies(http)] == [
        'temperature', 'humidity', 'battery_voltage', 'temperature', 'humidity', 'battery_voltage',
    ]


async def test_failed_metric_is_retried_without_reposting_successful_metrics(http, updater):
    sensor = EmonTHSensor(5, 'emon_sensors/emonth5')
    updater.add_sensor(sensor)
    voltage_posts = []

    def respond(request):
        if json.loads(request.content)['metric_type'] == 'battery_voltage':
            voltage_posts.append(request)
            return httpx.Response(503 if len(voltage_posts) == 1 else 200)
        return httpx.Response(200)

    http.post('http://foo/sensor/5/readings', respond)
    report(sensor)
    await updater.uploads.wait_idle()
    assert http.call_count == 3
    # The failed voltage upload must be retried, even when unchanged.
    report(sensor)
    await updater.uploads.wait_idle()
    assert http.call_count == 4
    assert len(voltage_posts) == 2


async def test_reporting_interval_is_per_sensor(http, updater):
    http.post('http://foo/sensor/5/readings', status_code=200)
    http.post('http://foo/sensor/6/readings', status_code=200)
    for sensor_id in (5, 6):
        sensor = EmonTHSensor(sensor_id, f'emon_sensors/emonth{sensor_id}')
        updater.add_sensor(sensor)
        report(sensor)
        report(sensor)
    await updater.uploads.wait_idle()
    assert http.call_count == 6


async def test_sensor_uploads_coalesce_and_keep_original_timestamps(http, updater):
    sensor = EmonTHSensor(2, 'sensors/2')
    updater.add_sensor(sensor)
    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def post(request):
        body = json.loads(request.content)
        if body['metric_type'] == 'temperature':
            sent.append(body)
            if len(sent) == 1:
                started.set()
                await release.wait()
        return httpx.Response(200)

    http.post('http://foo/sensor/2/readings', post)
    report(sensor, temperature=18)
    await asyncio.wait_for(started.wait(), 1)
    report(sensor, temperature=19)
    report(sensor, temperature=20)
    when = sensor.reading.when.isoformat()
    release.set()
    await updater.uploads.wait_idle()

    assert [body['value'] for body in sent] == [18, 20]
    assert sent[-1]['when'] == when


async def test_failed_upload_log_names_errors_without_a_message(http, updater, caplog):
    sensor = EmonTHSensor(5, 'emon_sensors/emonth5')
    updater.add_sensor(sensor)
    http.post('http://foo/sensor/5/readings', exc=httpx.ReadTimeout(''))
    report(sensor)
    await updater.uploads.wait_idle()
    assert 'Failed to post temperature update for sensor 5: ReadTimeout' in caplog.text
