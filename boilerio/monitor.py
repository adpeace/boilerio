#!/usr/bin/env python

from datetime import datetime, timezone

import asyncio
import logging
import time
import json
import httpx
from pathlib import Path
import paho.mqtt.client as mqtt

from . import config
from . import weather
from . import startup
from .background import KeyedJobs, add_message_callback
from .cached_resource import refresh_startup
from .version import software_version

logging.basicConfig()
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

class Monitor(object):
    """Measure elapsed heating rates; all `when` arguments are monotonic seconds."""

    CAPTURE_FIRST, CAPTURE_INTERVAL = list(range(2))

    def __init__(self, warmup_interval_s=600):
        self._boiler_on_time = None
        self._first_temp_recording = None
        self._first_temp_time = None
        self._mode = self.CAPTURE_FIRST
        self._outside_temperature = None
        self._warmup_interval = warmup_interval_s

    def set_outside_temperature(self, value):
        self._outside_temperature = value

    def temperature_update(self, temp, when):
        """Call to indicate tempreature update.  Returns a record to record or None.

        Returns a temperature gradient in degrees per hour if appropriate,
        otherwise None.  The return value will be pair:
            (delta temp, heating gradient)
        """
        if self._boiler_on_time is None:
            logger.debug("No boiler on time")
            return None

        if self._outside_temperature is None:
            logger.debug("No outside temperature")
            return None

        if (self._mode == self.CAPTURE_FIRST and
            (when - self._boiler_on_time > self._warmup_interval)):
            self._first_temp_recording = temp
            self._first_temp_time = when
            self._mode = self.CAPTURE_INTERVAL
            logger.debug("Captured first")
            return None

        # First temperature value captured: get one after the capture interval
        if (self._mode == self.CAPTURE_INTERVAL and
            (when - self._first_temp_time > 600)):
            delta_temp = temp - self._first_temp_recording
            delta_time = when - self._first_temp_time
            delta_time_hours = delta_time / 3600.0
            self._mode = self.CAPTURE_FIRST
            return (self._first_temp_recording - self._outside_temperature,
                    delta_temp / delta_time_hours)

        logger.debug("Not yet after the capture interval (now: %s, last: %s, boiler on %s, mode %d).",
                     'None' if when is None else str(when),
                     'None' if self._first_temp_time is None else
                        str(self._first_temp_time),
                     'None' if self._boiler_on_time is None else
                        str(self._boiler_on_time),
                     self._mode)
        return None

    def boiler_on(self, when):
        """Signal that the boiler was turned on."""
        if self._boiler_on_time is None:
            self._boiler_on_time = when

    def boiler_off(self, when):
        """Signal that the boiler was turned off, abandoning any measurement in progress."""
        self._boiler_on_time = None
        self._mode = self.CAPTURE_FIRST

class MqttMonitor(Monitor):
    def __init__(self, weather, gradient_callback_fn, warmup_interval_s=600):
        """Initialize MqttMonitor.

        gradient_callback_fn is a function that is called when a new
        gradient is found.  It should take two parameter: 'delta' and
        'gradient' which are the delta that the gradient was observed at
        and the inside gradient when heating was on in degrees C per hour.
        """
        self.weather = weather
        self.gradient_callback_fn = gradient_callback_fn

        super(MqttMonitor, self).__init__(warmup_interval_s)

    def mqtt_temperature_update(self, msg):
        logger.debug("%s: %s", msg.topic, msg.payload)
        now = time.monotonic()
        data = json.loads(msg.payload)

        # The weather service controls refresh and retry intervals.
        w = self.weather.latest()
        if w is not None:
            self.set_outside_temperature(w.temperature)
        try:
            temp = float(data['temperature'])
        except ValueError:
            logger.error("Unable to parse temperature value %s, ignoring", data['temperature'])
            return

        r = self.temperature_update(temp, now)
        if r is not None:
            logger.info("%s: Temperature gradient result: %s", msg.topic, str(r))
            self.gradient_callback_fn(datetime.now(timezone.utc), r[0], r[1])

    def mqtt_relay_update(self, msg):
        logger.debug("%s: %s", msg.topic, msg.payload)
        now = time.monotonic()
        data = json.loads(msg.payload)
        if data['cmd'] == 'OFF':
            self.boiler_off(now)
        elif data['cmd'] == 'ON':
            self.boiler_on(now)

def main():
    logger.info("Starting boilerio monitor %s", software_version())
    asyncio.run(run_monitor(config.load_config()))


async def run_monitor(conf):
    async with (config.backend_client(conf) as backend,
                httpx.AsyncClient(timeout=10) as public):
        weather_obj = weather.Weather(public, conf.get('weather', 'apikey'),
                                      conf.get('weather', 'location'))
        deadline = time.monotonic() + 30
        configuration = await startup.load_configuration(
            backend, 10, Path('/var/lib/boilerio/monitor-configuration'))
        await refresh_startup([weather_obj._resource], deadline - time.monotonic())
        zones, sensors = configuration.zones, configuration.sensors

        uploads = KeyedJobs()

        def post_gradient_fn(zone_id):
            def post_gradient(when, delta, gradient):
                data = {'when': when.isoformat(), 'delta': delta,
                        'gradient': gradient}

                async def upload():
                    try:
                        r = await backend.post(
                            f'/zones/{zone_id}/gradient_measurements', json=data)
                    except httpx.HTTPError as e:
                        logger.error("Failed to post gradient for zone %d: %s",
                                     zone_id, type(e).__name__)
                        return
                    logger.info("Posted gradient %s for zone %d, status code %d",
                                data, zone_id, r.status_code)

                uploads.submit(zone_id, upload)
            return post_gradient

        # Connect to MQTT:
        def mqtt_on_connect(client, userdata, flags, reason_code, properties):
            if reason_code.is_failure:
                logger.error("Error connecting to MQTT: %s", reason_code)
                return
            client.subscribe(conf.get('heating', 'info_basetopic') + '/#')
            for zone in zones:
                client.subscribe(sensors[zone.sensor_id].locator)
        mqttc = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        mqttc.username_pw_set(conf.get('mqtt', 'user'),
                              conf.get('mqtt', 'password'))
        mqttc.on_connect = mqtt_on_connect

        for zone in zones:
            zone_monitor = MqttMonitor(weather_obj, post_gradient_fn(zone.zone_id))
            relay_topic = (conf.get('heating', 'info_basetopic') + '/0x' +
                           format(int(zone.boiler_relay, 0), 'X'))
            add_message_callback(mqttc, sensors[zone.sensor_id].locator,
                                 zone_monitor.mqtt_temperature_update)
            add_message_callback(mqttc, relay_topic, zone_monitor.mqtt_relay_update)

        mqttc.connect(conf.get('mqtt', 'host'), 1883, 60)
        mqttc.loop_start()
        try:
            await asyncio.Event().wait()
        finally:
            mqttc.loop_stop()

if __name__ == "__main__":
    main()
