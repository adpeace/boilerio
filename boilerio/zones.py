import asyncio
from datetime import timedelta
import json
import logging
import math
import time

import httpx

from .cached_resource import CachedResource, FetchRequest
from .weather import WeatherReading

logging.basicConfig()
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


def parse_gradient_table(text):
    table = json.loads(text)
    if not isinstance(table, list) or any(
            not isinstance(row, dict) or
            not all(isinstance(row.get(field), (int, float))
                    for field in ('delta', 'gradient'))
            for row in table):
        raise ValueError('Expected a list of numeric gradient measurements')
    return table


class ZoneController(object):
    """Connect a schedule, thermostat, and temperature sensor."""

    STATE_REPORT_RETRY_INTERVAL = timedelta(minutes=1)

    def __init__(self, zone, sensor, thermostat_obj, backend: httpx.AsyncClient,
                 weather, gradient_table_update_frequency=timedelta(hours=1),
                 gradient_table_cache_path=None, clock=time.monotonic):
        """Initialize a zone controller.

        Note that the weather is updated on each iteration so the weather
        object needs to do caching to avoid frequent API calls."""
        self.zone = zone
        self._last_reported_state = None
        self._report: asyncio.Task | None = None
        self.clock = clock
        self.thermostat = thermostat_obj
        self.thermostat.set_state_change_callback(self.thermostat_state_callback)
        self._sensor = sensor
        self.backend = backend

        self.reported_state = {
                'time_to_target': None,
                'state': 'Unknown',
                'target': None,
                'current_temp': None,
                'current_outside_temp': None,
                'dutycycle': None,
                'target_overridden': None,
                }
        self._next_state_report_attempt = None
        self.gradient_table = []
        self._gradient_resource = CachedResource(
            FetchRequest(backend, f'/zones/{zone.zone_id}/gradients', parse_gradient_table),
            cache_path=gradient_table_cache_path,
            update_interval=gradient_table_update_frequency, clock=clock)
        self.weather = weather

    def thermostat_state_callback(self, new_state, dutycycle):
        self._update_state(state=new_state, dutycycle=dutycycle)

    def _update_state(self, **kwargs):
        """Update fields in the zone's reported state."""
        new_state = self.reported_state.copy()
        new_state.update(**kwargs)
        if new_state != self.reported_state:
            self.reported_state = new_state
            logger.debug("State change: %s", str(kwargs))

    def _should_report_state(self, tick: float) -> bool:
        """Return whether changed state is eligible for upload at tick."""
        return (self.reported_state != self._last_reported_state and
                (self._next_state_report_attempt is None or tick >= self._next_state_report_attempt))

    def get_time_to_target(self, outside: WeatherReading | None) -> timedelta | None:
        """Return the estimated time to reach the target temperature, or None."""
        # This algorithm overestimates the time taken because it uses the
        # gradient at the start of heating, whereas it should be using an
        # integral over time.

        # If we're not heating, just return nothing:
        if (outside is None or not self.thermostat.is_heating or
            self._sensor.reading is None or
            self.thermostat.target < self._sensor.reading.temperature):
            return None
        else:
            delta_t = self._sensor.reading.temperature - outside.temperature

            # Find a gradient where the delta between inside and out was
            # closest to the current temperature:
            match = None
            for gradient in self.gradient_table:
                if match is None:
                    match = gradient
                elif (abs(gradient['delta'] - delta_t)
                        < abs(match['delta'] - delta_t)):
                    match = gradient

            # Now use it to estimate heating time:
            if match is None or not math.isfinite(match['gradient']) or match['gradient'] <= 0:
                return None
            amount_to_heat = self.thermostat.target - self._sensor.reading.temperature
            return timedelta(hours=(amount_to_heat / match['gradient']))

    def report_updated_state(self, tick: float) -> None:
        """Start reporting changed zone state, unless a report is in progress."""
        if self._report is None and self._should_report_state(tick):
            self._report = asyncio.create_task(self._report_state(self.reported_state.copy()))

    async def _report_state(self, state) -> None:
        try:
            if await self._post_state(state):
                self._last_reported_state = state
                self._next_state_report_attempt = None
            else:
                self._next_state_report_attempt = (
                    self.clock() + self.STATE_REPORT_RETRY_INTERVAL.total_seconds())
        finally:
            self._report = None

    async def _post_state(self, state) -> bool:
        url = f'/zones/{self.zone.zone_id}/reported_state'
        try:
            r = await self.backend.post(url, json=state)
        except httpx.HTTPError as e:
            logger.error("Couldn't update state (zone %d, url %s): %s",
                         self.zone.zone_id, url, type(e).__name__)
            return False
        if r.status_code == 200:
            logger.info("Reported new state for zone %d: %s",
                    self.zone.zone_id, state)
            return True
        else:
            logger.error("Couldn't update state (zone %d, url %s, data %s)",
                    self.zone.zone_id, url, state)
            return False

    async def iteration(self, scheduler, now, tick, fetch_deadline: float | None = None):
        """Update zone control and reports, waiting for fresh data until fetch_deadline."""
        # Update target temperature by polling scheduler
        target = scheduler.target(now, self.zone.zone_id)
        reading = self._sensor.reading
        self._update_state(
            current_temp=reading.temperature if reading is not None else None,
            target_overridden=scheduler.target_overridden(now,
                                                          self.zone.zone_id))
        if self.thermostat.target != target:
            logger.info("Updating target temperature (%s -> %s) for zone %d",
                        str(self.thermostat.target), str(target), self.zone.zone_id)
            self.thermostat.set_target_temperature(target)
            self._update_state(target=target)

        # Update gradient table:
        table = await self._gradient_resource.get(fetch_deadline)
        if table is not None:
            self.gradient_table = table

        # Update thermostat:
        self.thermostat.interval_elapsed(tick)

        # Update weather:
        current_weather = await self.weather.get_weather(fetch_deadline)
        time_to_target = self.get_time_to_target(current_weather)
        self._update_state(
            current_outside_temp=(current_weather.temperature
                                  if current_weather is not None else None),
            time_to_target=(time_to_target.total_seconds()
                            if time_to_target is not None else None))

        self.report_updated_state(tick)
