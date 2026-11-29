"""A fake HTTP server and deterministic clock for HTTP scheduling tests."""

import inspect
import json as jsonlib

import httpx


class Clock:
    def __init__(self, value=0):
        self.value = value

    def __call__(self):
        return self.value


async def read_at(resource, tick):
    """Read a resource at tick, waiting for any refresh to complete."""
    resource.clock.value = tick
    return await resource.get(tick + 5)


async def iterate_at(controller, now, tick):
    """Run one iteration of an AllZoneController at tick."""
    controller.clock.value = tick
    await controller.iteration(now, tick)


class FakeHttp:
    """Canned HTTP responses by method and URL (ignoring the query), with a request log.

    A route is an httpx.Response, an exception to raise, or a (possibly async)
    function of the request returning either.
    """

    def __init__(self):
        self.routes = {}
        self.requests = []

    def route(self, method, url, response=None, *, json=None, text=None, status_code=200, exc=None):
        if response is None and exc is None:
            response = httpx.Response(status_code, text=jsonlib.dumps(json) if text is None else text)
        self.routes[method, url] = exc if exc is not None else response

    def get(self, url, *args, **kwargs):
        self.route('GET', url, *args, **kwargs)

    def post(self, url, *args, **kwargs):
        self.route('POST', url, *args, **kwargs)

    @property
    def call_count(self):
        return len(self.requests)

    @property
    def last_request(self):
        return self.requests[-1]

    async def _handle(self, request):
        self.requests.append(request)
        url = str(request.url.copy_with(query=None))
        result = self.routes.get((request.method, url), httpx.Response(404))
        if callable(result) and not isinstance(result, httpx.Response):
            result = result(request)
            if inspect.isawaitable(result):
                result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    def client(self, base_url='', **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle), base_url=base_url, **kwargs)
