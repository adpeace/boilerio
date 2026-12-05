import json
import time

import pytest

from boilerio import weather
from .http_helpers import FakeHttp


RESPONSE = {
    'main': {'temp': 9.42, 'humidity': 76},
    'sys': {'sunrise': 1546243745, 'sunset': 1546271815},
}
READING = weather.WeatherReading(9.42, 76.0, 1546243745, 1546271815)


async def test_weather_parses_reading_and_sends_query_parameters():
    http = FakeHttp()
    service = weather.weather_resource(http.client(), 'apikey', 'Girton,GB')
    http.get(weather.WEATHER_API_ENDPOINT, json=RESPONSE)
    assert await service.get(time.monotonic() + 5) == READING
    assert dict(http.last_request.url.params) == {
        'q': 'Girton,GB', 'apikey': 'apikey', 'units': 'metric',
    }


@pytest.mark.parametrize('section,field,value', [
    ('main', 'temp', 'nan'), ('main', 'humidity', 'inf'), ('sys', 'sunrise', float('inf')),
])
def test_weather_rejects_nonfinite_readings(section, field, value):
    payload = {**RESPONSE, section: {**RESPONSE[section], field: value}}
    with pytest.raises(ValueError, match='finite'):
        weather.parse_weather(json.dumps(payload))
