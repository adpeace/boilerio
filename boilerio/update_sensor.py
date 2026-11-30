import datetime
import logging

import httpx

from .background import KeyedJobs

REPORT_INTERVAL_SECONDS = 15 * 60

logging.basicConfig()
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


class TempSensorUpdater(object):
    def __init__(self, backend: httpx.AsyncClient):
        self.backend = backend
        self.uploads = KeyedJobs()
        self._last_reports = {}

    def add_sensor(self, sensor):
        sensor.add_callback(self._sensor_callback)

    async def _publish_updated_value(self, sensor_id: int, metric_type: str, when: datetime.datetime, value: float) -> None:
        data = {
            'metric_type': metric_type,
            'when': when.isoformat(),
            'value': value,
        }
        r = await self.backend.post(f'/sensor/{sensor_id}/readings', json=data)
        r.raise_for_status()

    def _sensor_callback(self, sensor):
        reading = sensor.reading
        for metric_type, value in (
                ('temperature', reading.temperature),
                ('humidity', reading.relative_humidity),
                ('battery_voltage', reading.battery_voltage)):
            if value is None:
                continue
            key = (sensor.sensor_id, metric_type)

            def upload(key=key, value=value, when=reading.when,
                       received_at=reading.received_at):
                return self._upload_metric(key, value, when, received_at)

            self.uploads.submit(key, upload)

    async def _upload_metric(self, key, value, when, received_at):
        previous = self._last_reports.get(key)
        if (previous is not None and previous[0] == value and
                received_at - previous[1] < REPORT_INTERVAL_SECONDS):
            return
        try:
            await self._publish_updated_value(*key, when, value)
            # Failed uploads can retry on the next actual MQTT report.
            self._last_reports[key] = (value, received_at)
        except Exception as e:
            # Some exceptions, such as httpx timeouts, have no message.
            logger.error('Failed to post %s update for sensor %d: %s', key[1], key[0], str(e) or type(e).__name__)
