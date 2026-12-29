"""Fake GARDENA authentication and smart system APIs, only used by the tests"""
import json

from aiohttp import WSMsgType, web


def v(value):
    return {"value": value, "timestamp": "2026-01-01T00:00:00.000+00:00"}


def common(device_id, name):
    return {"id": device_id, "type": "COMMON", "attributes": {
        "name": {"value": name}, "batteryLevel": v(80), "batteryState": v("OK"), "rfLinkLevel": v(70),
        "rfLinkState": v("ONLINE"), "serial": {"value": f"serial-{device_id}"}, "modelType": {"value": f"model {name}"}}}


def valve(service_id, name):
    return {"id": service_id, "type": "VALVE", "attributes": {
        "name": {"value": name}, "activity": v("CLOSED"), "state": v("OK"), "lastErrorCode": v("NO_MESSAGE")}}


def default_services():
    return [
        {"id": "gateway", "type": "DEVICE", "relationships": {}},
        common("gateway", "Gateway"),
        {"id": "mower", "type": "DEVICE", "relationships": {}},
        common("mower", "MySileno"),
        {"id": "mower:m", "type": "MOWER", "attributes": {
            "activity": v("PARKED_TIMER"), "state": v("OK"), "lastErrorCode": v("NO_MESSAGE"), "operatingHours": {"value": 12}}},
        common("socket", "Socket"),
        {"id": "socket", "type": "POWER_SOCKET", "attributes": {"activity": v("OFF"), "state": v("OK"), "lastErrorCode": v("NO_MESSAGE")}},
        common("irrigation", "Irrigation"),
        {"id": "irrigation", "type": "VALVE_SET", "attributes": {"state": v("OK"), "lastErrorCode": v("NO_MESSAGE")}},
        valve("irrigation:1", "Lawn"),
        valve("irrigation:2", "Hedge"),
        common("water", "Water"),
        valve("water", "Tap"),
        common("sensor", "Sensor"),
        {"id": "sensor", "type": "SENSOR", "attributes": {
            "soilHumidity": v(40), "soilTemperature": v(12), "ambientTemperature": v(15), "lightIntensity": v(1000)}},
        common("soil", "Soil"),
        {"id": "soil", "type": "SENSOR", "attributes": {"soilHumidity": v(41), "soilTemperature": v(13)}},
    ]


class FakeGardena:
    def __init__(self):
        self.services = default_services()
        self.calls = []
        self.commands = []
        self.websockets = []
        self.tokens = 0
        self.valid_token = None
        # (method, path) -> list of status to answer before working normally
        self.failures = {}

    async def start(self):
        app = web.Application()
        app.router.add_post("/v1/oauth2/token", self._token)
        app.router.add_post("/v1/oauth2/revoke", self._revoke)
        app.router.add_get("/v2/locations", self._locations)
        app.router.add_get("/v2/locations/{id}", self._location)
        app.router.add_post("/v2/websocket", self._websocket_url)
        app.router.add_put("/v2/command/{id}", self._command)
        app.router.add_get("/ws", self._websocket)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    async def stop(self):
        await self._runner.cleanup()

    async def send(self, service):
        await self.websockets[-1].send_str(service if isinstance(service, str) else json.dumps(service))

    def count(self, method, path):
        return self.calls.count((method, path))

    def _check(self, request):
        self.calls.append((request.method, request.path))
        failures = self.failures.get((request.method, request.path))
        status = failures.pop(0) if failures else None
        if status is None and (request.headers.get("Authorization") != f"Bearer {self.valid_token}" or request.headers.get("X-Api-Key") != "id"):
            status = 401
        if status is not None:
            return web.json_response({"errors": [{"title": "fake error"}]}, status=status)

    async def _token(self, request):
        form = await request.post()
        if form["client_secret"] != "secret" or form["grant_type"] != "client_credentials":
            return web.json_response({"error_description": "bad credentials"}, status=400)
        self.tokens += 1
        self.valid_token = f"token{self.tokens}"
        return web.json_response({"access_token": self.valid_token, "expires_in": 86400})

    async def _revoke(self, request):
        self.calls.append(("POST", "/revoke"))
        return web.Response()

    async def _locations(self, request):
        return self._check(request) or web.json_response({"data": [{"id": "loc", "type": "LOCATION", "attributes": {"name": "Garden"}}]})

    async def _location(self, request):
        return self._check(request) or web.json_response({
            "data": {"id": "loc", "type": "LOCATION", "relationships": {"devices": {"data": [{"id": "mower", "type": "DEVICE"}]}}},
            "included": self.services})

    async def _websocket_url(self, request):
        error = self._check(request)
        if error is None:
            assert (await request.json())["data"]["attributes"]["locationId"] == "loc"
        return error or web.json_response({"data": {"id": "x", "type": "WEBSOCKET", "attributes": {"validity": 30, "url": f"{self.url}/ws"}}}, status=201)

    async def _command(self, request):
        error = self._check(request)
        if error is None:
            data = (await request.json())["data"]
            self.commands.append((request.match_info["id"], data["type"], data["attributes"]))
        return error or web.Response(status=202)

    async def _websocket(self, request):
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        self.websockets.append(websocket)
        async for message in websocket:
            if message.type == WSMsgType.ERROR:
                break
        return websocket
