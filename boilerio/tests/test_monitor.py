from boilerio import monitor
from boilerio.weather import WeatherReading
import asyncio
import httpx
from pathlib import Path
import json
from configparser import RawConfigParser
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from .http_helpers import FakeHttp

@pytest.fixture
def relay(monkeypatch):
    """An MqttMonitor driven by messages at controlled times; returns (worker, ON, OFF, reading, gradients)."""
    now = [0.0]
    monkeypatch.setattr(monitor.time, 'monotonic', lambda: now[0])
    weather = Mock()
    weather.latest.return_value = WeatherReading(10, 76, 0, 0)
    gradients = []
    worker = monitor.MqttMonitor(
        weather, lambda when, delta, gradient: gradients.append((delta, gradient)))

    def send(handler, payload, at):
        now[0] = at
        handler(SimpleNamespace(topic='t', payload=json.dumps(payload)))

    return SimpleNamespace(
        gradients=gradients,
        on=lambda at: send(worker.mqtt_relay_update, {'cmd': 'ON'}, at),
        off=lambda at: send(worker.mqtt_relay_update, {'cmd': 'OFF'}, at),
        reading=lambda temp, at: send(
            worker.mqtt_temperature_update, {'temperature': temp}, at))


def test_gradient_is_measured_after_warmup(relay):
    relay.reading(19, 0)  # Boiler not on: ignored.
    relay.on(100)
    relay.reading(20, 700)  # Exactly the warmup interval: still ignored.
    relay.reading(20, 701)  # First reading after warmup is captured.
    relay.reading(21, 1301)  # Exactly the capture interval: not yet.
    assert relay.gradients == []
    relay.reading(22, 4301)  # 2 degrees in an hour, from 10 degrees outside.
    assert relay.gradients == [(10, 2.0)]


def test_relay_off_stops_capture(relay):
    relay.on(0)
    relay.reading(20, 601)
    relay.off(700)
    relay.reading(22, 4300)
    assert relay.gradients == []


def test_relay_off_mid_capture_restarts_measurement_on_next_cycle(relay):
    relay.on(0)
    relay.reading(20, 601)  # Captured, then the boiler turns off before the interval ends.
    relay.off(700)
    relay.on(5000)
    relay.reading(15, 5100)  # Warming up: the old capture must not pair with this reading.
    relay.reading(15, 5601)
    relay.reading(18, 9201)
    assert relay.gradients == [(5, 3.0)]


def test_next_relay_cycle_measures_another_gradient(relay):
    relay.on(0)
    relay.reading(20, 601)
    relay.reading(22, 4201)
    relay.off(4300)
    relay.on(5000)
    relay.reading(20, 5500)  # Still warming up.
    relay.reading(20, 5601)
    relay.reading(23, 9201)
    assert relay.gradients == [(10, 2.0), (10, 3.0)]


def test_boiler_already_on():
    """Check that multiple boiler on messages don't cause a problem."""
    m = monitor.Monitor(warmup_interval_s=60)
    t = 0.0
    m.set_outside_temperature(10)

    # First update should not capture temperature because the boiler isn't on long enough
    assert m.temperature_update(20, t) == None
    m.boiler_on(t)

    # Next update should be captured:
    m.boiler_on(t + 119)
    assert m.temperature_update(21, t + 120) == None

    # Final update should produce a result:
    m.boiler_on(t + 1319)
    assert m.temperature_update(23, t + 1320) == (11, 6.0)


@pytest.fixture
def monitor_client(monkeypatch, tmp_path):
    """Run the monitor against a fake backend and weather service; returns (mqtt, http)."""
    config = RawConfigParser()
    config.read_dict({
        'heating': {'backend_url': 'https://scheduler', 'info_basetopic': 'heating/zone/info'},
        'mqtt': {'host': 'broker', 'user': 'user', 'password': 'password'},
        'weather': {'apikey': 'test', 'location': 'London,UK'},
    })
    (tmp_path / 'monitor-configuration').write_text(json.dumps({
        'system': {'timezone': 'Europe/London'},
        'sensors': [{'sensor_id': 2, 'locator': 'sensors/living'}],
        'zones': [{'zone_id': 7, 'name': 'Living room', 'boiler_relay': '0xBA', 'sensor_id': 2}],
    }))
    monkeypatch.setattr(monitor, 'Path', lambda configured_path: tmp_path / Path(configured_path).name)
    http = FakeHttp()  # Unrouted URLs (the backend's configuration, weather) return 404.
    monkeypatch.setattr(monitor.config, 'backend_client',
                        lambda conf: http.client(base_url=conf.get('heating', 'backend_url')))
    monkeypatch.setattr(monitor, 'httpx', SimpleNamespace(
        AsyncClient=lambda **kwargs: http.client(**kwargs), HTTPError=httpx.HTTPError))
    mqtt = Mock()
    monkeypatch.setattr(monitor.config.mqtt, 'Client', Mock(return_value=mqtt))
    started = asyncio.Event()

    async def run(on_start=lambda: None, until=started):
        """Run the monitor until `until` is set, then stop it."""
        mqtt.loop_start.side_effect = lambda: (on_start(), started.set())
        task = asyncio.create_task(monitor.run_monitor(config))
        await asyncio.wait_for(until.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        mqtt.loop_stop.assert_called_once()
    mqtt.run, mqtt.http = run, http
    return mqtt


async def test_offline_monitor_subscribes_to_sensor_from_monitor_snapshot(monitor_client):
    mqtt = monitor_client

    await mqtt.run(lambda: mqtt.on_connect(
        mqtt, None, None, SimpleNamespace(is_failure=False), None))

    mqtt.subscribe.assert_any_call('sensors/living')
    mqtt.subscribe.assert_any_call('heating/zone/info/#')
    topics = [call.args[0] for call in mqtt.message_callback_add.call_args_list]
    assert 'heating/zone/info/0xBA' in topics


async def test_missing_weather_is_retried_on_next_sensor_report():
    weather = Mock()
    weather.latest = Mock(side_effect=[None, WeatherReading(10, 76, 0, 0)])
    worker = monitor.MqttMonitor(weather, Mock())
    message = SimpleNamespace(topic='sensor', payload='{"temperature": 20}')

    worker.mqtt_temperature_update(message)
    assert worker._outside_temperature is None
    worker.mqtt_temperature_update(message)
    assert worker._outside_temperature == 10


async def test_monitor_posts_gradient_to_backend(monkeypatch, monitor_client):
    http = monitor_client.http
    posted = asyncio.Event()
    http.post('https://scheduler/zones/7/gradient_measurements',
              lambda request: (posted.set(), httpx.Response(200))[1])
    monkeypatch.setattr(monitor.weather.CachedResource, 'latest',
                        Mock(return_value=WeatherReading(10, 76, 0, 0)))
    monkeypatch.setattr(monitor.Monitor, 'temperature_update', lambda *args: (10, 2))
    callbacks = {}
    monitor_client.message_callback_add.side_effect = lambda topic, handler: callbacks.update({topic: handler})

    await monitor_client.run(lambda: callbacks['sensors/living'](
        None, None, SimpleNamespace(topic='sensors/living', payload='{"temperature": 20}')),
        until=posted)

    measurement = json.loads(http.last_request.content)
    assert measurement['delta'] == 10
    assert measurement['gradient'] == 2
