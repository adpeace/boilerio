#!/usr/bin/env python

"""Operate heating schedule."""

import asyncio
import sys
import json
import datetime
from datetime import timedelta
import logging
import time
import math
from pathlib import Path

import httpx
import paho.mqtt.client as mqtt

from .backend import model # XXX
from . import config
from . import thermostat
from . import update_sensor
from . import weather
from . import zones
from . import startup
from .background import add_message_callback
from .cached_resource import CachedResource, refresh_startup
from .version import software_version

logging.basicConfig()
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

strptime = datetime.datetime.strptime
strftime = datetime.datetime.strftime

class MqttBoiler(object):
    """Control boiler using MQTT commands."""
    # Time after which we might re-issue the same command to the boiler
    REISSUE_TIMEOUT = timedelta(0, 120)

    def __init__(self, thermostat_id, mqttc, zone_demand_topic):
        self.mqttc = mqttc
        self.zone_demand_topic = zone_demand_topic
        self.last_cmd = None
        self.last_cmd_time = None
        self.thermostat_id = thermostat_id

    def _command(self, cmd):
        now = time.monotonic()
        if cmd != self.last_cmd or \
           self.last_cmd_time < now - self.REISSUE_TIMEOUT.total_seconds():
            logger.debug("Issuing boiler command %s for relay %s", cmd, self.thermostat_id)
            result = self.mqttc.publish(self.zone_demand_topic, json.dumps({
                'thermostat': self.thermostat_id,
                'command': cmd}))
            # A command that couldn't be sent (e.g. while disconnected) is retried next time.
            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                self.last_cmd = cmd
                self.last_cmd_time = now

    def on(self):
        self._command('O')

    def off(self):
        self._command('X')

class SchedulerTemperaturePolicy(object):
    ENTRY_TARGET_OVERRIDE = -2

    def __init__(self, schedule, tgt_override, heating_timezone):
        """Initialise policy object from FullSchedule and override.

        Note that FullSchedule is basically a wrapper around a list but
        requires that the entries are sorted by day then time then zone.
        """
        self.heating_timezone = heating_timezone
        self.schedule = schedule
        self.target_override = tgt_override

    @classmethod
    def from_json(cls, j, heating_timezone):
        data = json.loads(j)

        def temperature(value):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError('Expected a finite temperature or null')
            return value

        entries = []
        for day in sorted(data['schedule']):
            for item in data['schedule'][day]:
                for zone in item['zones']:
                    entries.append((
                        int(day),
                        strptime(item['when'], "%H:%M").time(),
                        zone['zone'],
                        temperature(zone['temp'])
                        ))
        schedule = model.FullSchedule(entries)
        tgt_override = data['target_override']
        tgt_override = [
            model.TargetOverride(datetime.datetime.fromisoformat(t['until']),
                                 temperature(t['temp']), t['zone'])
            for t in tgt_override
            ]
        return cls(schedule, tgt_override, heating_timezone)

    def get_day(self, day, zone):
        """Determine the schedule for today covering the full 24h.

        Uses the overall schedule and any schedule overrides (but not
        target tmperature overrides) in place.

        Returns a list of the form:
            [ (starttime, zone, temperature) ]
        """
        sched_for_zone = [e for e in self.schedule.entries
                          if e[2] == zone]
        if not sched_for_zone:
            return []

        entries = []

        # Populate with the day's entries.  Add an entry from the start
        # of the day based on entry prior to that day:
        candidate_beginning = None
        for sday, starttime, entry_zone, temp in sched_for_zone:
            if entry_zone != zone:
                continue
            if sday == day:
                entries.append((starttime, zone, temp))
            elif sday < day:
                candidate_beginning = temp
        if candidate_beginning is None:
            # Wasn't an earlier entry, use the last one in the schedule:
            _, _, _, temp = sched_for_zone[-1]
            candidate_beginning = temp
        # Check whether we need to fill in the start:
        if not entries or entries[0][0] != datetime.time(0, 0):
            entries.insert(0, (datetime.time(0, 0), zone, candidate_beginning))

        return entries

    def target_overridden(self, now, zone):
        if self.target_override is not None:
            return any(t.zone == zone and t.end > now
                       for t in self.target_override)
        return False

    def target(self, now, zone):
        """Determine temperature target at datetime now."""
        # First check if we are still within an override:
        if self.target_override is not None:
            for override in self.target_override:
                if override.zone == zone and override.end > now:
                    return override.temp

        local_now = now.astimezone(self.heating_timezone)
        day_schedule = self.get_day(local_now.weekday(), zone)
        now_time = local_now.time()

        # Iterate over the schedule finding the last entry with a lower time
        # than the requested time.  If we don't find one, we need the last
        # entry from the day before.
        target = None
        for sched_time, _, sched_target in day_schedule:
            if sched_time <= now_time:
                target = sched_target
            else:
                break
        return target

def subscribe_to_sensors(client, sensors):
    for sensor in sensors.values():
        client.subscribe(sensor.locator)

class AllZoneController(object):
    """Controller for multiple zones.

    Interfaces between the web API and a set of local zone controllers."""

    SCHEDULER_UPDATE_INTERVAL = timedelta(seconds=60)
    FETCH_WAIT_SECONDS = 5

    def __init__(self, backend: httpx.AsyncClient, zone_controllers, heating_timezone,
                 schedule_cache_path=None, clock=time.monotonic):
        self.clock = clock
        self.scheduler = None
        self._schedule_resource = CachedResource(
            backend, '/schedule',
            lambda text: SchedulerTemperaturePolicy.from_json(text, heating_timezone),
            cache_path=schedule_cache_path,
            update_interval=self.SCHEDULER_UPDATE_INTERVAL, clock=clock)
        self.zone_controllers = zone_controllers

    async def iteration(self, now: datetime.datetime, tick: float) -> None:
        """Perform one iteration of the control loop

        :param datetime now: The current wall-clock time.
        :param float tick: Monotonic time in seconds."""
        fetch_deadline = self.clock() + self.FETCH_WAIT_SECONDS
        self.scheduler = await self._schedule_resource.get(fetch_deadline)

        # Update thermostats:
        if self.scheduler:
            for controller in self.zone_controllers:
                await controller.iteration(self.scheduler, now, tick, fetch_deadline)


async def build_controller(conf, backend: httpx.AsyncClient, public_http: httpx.AsyncClient, mqttc,
                           cache_dir=Path('/var/lib/boilerio'), startup_timeout=30, clock=time.monotonic):
    """Return a multi-zone controller and its sensors after loading startup data."""
    # Complete bounded startup refreshes before the control loop starts using cached data.
    deadline = clock() + startup_timeout
    cache_dir = Path(cache_dir)
    outdoor_weather = weather.weather_resource(public_http,
                                               conf.get('weather', 'apikey'),
                                               conf.get('weather', 'location'),
                                               cache_time=timedelta(minutes=20), clock=clock)
    configuration = await startup.load_configuration(
        backend, min(10, startup_timeout), cache_dir / 'configuration', clock)
    sensor_updater = update_sensor.TempSensorUpdater(backend)
    for sensor in configuration.sensors.values():
        add_message_callback(mqttc, sensor.locator, sensor.handle_message)
        sensor_updater.add_sensor(sensor)

    controllers = []
    for zone in configuration.zones:
        boiler = MqttBoiler(zone.boiler_relay, mqttc,
                            conf.get('heating', 'demand_request_topic'))
        sensor = configuration.sensors[zone.sensor_id]
        controller = zones.ZoneController(
            zone, sensor, thermostat.Thermostat(boiler, sensor),
            backend, outdoor_weather,
            gradient_table_cache_path=cache_dir / f'gradients-{zone.zone_id}', clock=clock)
        controllers.append(controller)

    controller = AllZoneController(
        backend, controllers, configuration.timezone,
        schedule_cache_path=cache_dir / 'schedule', clock=clock)
    await refresh_startup([controller._schedule_resource] + [
        zone._gradient_resource for zone in controllers] + [outdoor_weather],
        deadline - clock())
    return controller, configuration.sensors


async def run(conf):
    sensors = {}
    mqttc = config.mqtt_client(conf, lambda client: subscribe_to_sensors(client, sensors))
    async with config.backend_client(conf) as backend, \
            httpx.AsyncClient(timeout=10) as public_http:
        controller, configured_sensors = await build_controller(conf, backend, public_http, mqttc)
        sensors.update(configured_sensors)
        mqttc.loop_start()
        try:
            while True:
                await controller.iteration(datetime.datetime.now(datetime.timezone.utc), time.monotonic())
                await asyncio.sleep(1)
        finally:
            mqttc.loop_stop()


def main():
    logger.info("Starting boilerio-controller %s", software_version())
    try:
        asyncio.run(run(config.load_config()))
    except startup.ConfigurationUnavailable as error:
        logger.critical("%s", error)
        sys.exit(1)

if __name__ == "__main__":
    main()
