"""Small asyncio client for the GARDENA smart system API v2.

API documentation: https://developer.husqvarnagroup.cloud/apis/gardena-smart-system-api
"""
import asyncio
import json
import logging
import time
import uuid
from urllib.parse import quote

import aiohttp

AUTHENTICATION_HOST = "https://api.authentication.husqvarnagroup.dev"
SMART_HOST = "https://api.smart.gardena.dev"

REQUEST_TIMEOUT = 30
# The API closes websockets after 10 minutes of inactivity and recommends this interval
PING_INTERVAL = 150

# The API blocks applications making more than 700 requests per week and each connection costs 2 requests.
# With one attempt every 30 minutes at worst, a permanent failure stays under this limit.
RETRY_DELAY_MIN = 10
RETRY_DELAY_MAX = 1800
# Used when the API can't be reached at all (these attempts don't count in the API limit)
RETRY_DELAY_MAX_UNREACHABLE = 60
# A connection which lasted at least this time is considered as healthy
HEALTHY_CONNECTION_DURATION = 1800
# Gardena closes each websocket after 2 hours: a disconnection is only reported if the connection isn't back after this time
DISCONNECTION_GRACE_PERIOD = 60

NOT_AVAILABLE = "N/A"

logger = logging.getLogger(__name__)


class GardenaError(Exception):
    """The API refused a request or answered something unexpected"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Device:
    """State of a device. Public attributes are the ones published to MQTT."""

    type = NOT_AVAILABLE
    # command name -> (API control type, API command, required parameters)
    commands = {}

    def __init__(self, device_id):
        self.id = device_id
        self.type = type(self).type
        self.battery_level = NOT_AVAILABLE
        self.battery_state = NOT_AVAILABLE
        self.name = NOT_AVAILABLE
        self.rf_link_level = NOT_AVAILABLE
        self.rf_link_state = NOT_AVAILABLE
        self.serial = NOT_AVAILABLE
        self.model_type = NOT_AVAILABLE

    def infos(self):
        return {name: value for name, value in vars(self).items() if not name.startswith("_")}

    def update(self, service):
        attributes = service.get("attributes") or {}
        if service["type"] == "COMMON":
            self._set(attributes, "battery_level", "batteryLevel")
            self._set(attributes, "battery_state", "batteryState")
            self._set(attributes, "name", "name")
            self._set(attributes, "rf_link_level", "rfLinkLevel")
            self._set(attributes, "rf_link_state", "rfLinkState")
            self._set(attributes, "serial", "serial")
            self._set(attributes, "model_type", "modelType")
        else:
            self._update_service(service["type"], service["id"], attributes)

    def _update_service(self, service_type, service_id, attributes):
        pass

    def _set(self, attributes, name, api_name):
        # updates are partial: a missing attribute is unchanged, a null one is removed
        if api_name in attributes:
            setattr(self, name, _value(attributes[api_name]))

    def _service_id(self, control_type, params):
        """Id of the service which has to receive the command"""
        raise NotImplementedError


def _value(attribute):
    if attribute is None or attribute.get("value") is None:
        return NOT_AVAILABLE
    return attribute["value"]


class Mower(Device):
    type = "MOWER"
    commands = {
        "start_seconds_to_override": ("MOWER_CONTROL", "START_SECONDS_TO_OVERRIDE", ("duration",)),
        "start_dont_override": ("MOWER_CONTROL", "START_DONT_OVERRIDE", ()),
        "park_until_next_task": ("MOWER_CONTROL", "PARK_UNTIL_NEXT_TASK", ()),
        "park_until_further_notice": ("MOWER_CONTROL", "PARK_UNTIL_FURTHER_NOTICE", ()),
    }

    def __init__(self, device_id):
        super().__init__(device_id)
        self.activity = NOT_AVAILABLE
        self.operating_hours = NOT_AVAILABLE
        self.state = NOT_AVAILABLE
        self.last_error_code = NOT_AVAILABLE
        self.mower_id = None

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "MOWER":
            self.mower_id = service_id
            self._set(attributes, "activity", "activity")
            self._set(attributes, "operating_hours", "operatingHours")
            self._set(attributes, "state", "state")
            self._set(attributes, "last_error_code", "lastErrorCode")

    def _service_id(self, control_type, params):
        return self.mower_id


class PowerSocket(Device):
    type = "POWER_SOCKET"
    commands = {
        "start_seconds_to_override": ("POWER_SOCKET_CONTROL", "START_SECONDS_TO_OVERRIDE", ("duration",)),
        "start_override": ("POWER_SOCKET_CONTROL", "START_OVERRIDE", ()),
        "stop_until_next_task": ("POWER_SOCKET_CONTROL", "STOP_UNTIL_NEXT_TASK", ()),
        "pause": ("POWER_SOCKET_CONTROL", "PAUSE", ()),
        "unpause": ("POWER_SOCKET_CONTROL", "UNPAUSE", ()),
    }

    def __init__(self, device_id):
        super().__init__(device_id)
        self.activity = NOT_AVAILABLE
        self.state = NOT_AVAILABLE
        self.last_error_code = NOT_AVAILABLE
        self._socket_id = device_id

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "POWER_SOCKET":
            self._socket_id = service_id
            self._set(attributes, "activity", "activity")
            self._set(attributes, "state", "state")
            self._set(attributes, "last_error_code", "lastErrorCode")

    def _service_id(self, control_type, params):
        return self._socket_id


class SmartIrrigationControl(Device):
    type = "SMART_IRRIGATION_CONTROL"
    commands = {
        "start_seconds_to_override": ("VALVE_CONTROL", "START_SECONDS_TO_OVERRIDE", ("duration", "valve_id")),
        "stop_until_next_task": ("VALVE_CONTROL", "STOP_UNTIL_NEXT_TASK", ("valve_id",)),
        "pause": ("VALVE_CONTROL", "PAUSE", ("valve_id",)),
        "unpause": ("VALVE_CONTROL", "UNPAUSE", ("valve_id",)),
        "stop_all_valves": ("VALVE_SET_CONTROL", "STOP_UNTIL_NEXT_TASK", ()),
    }

    def __init__(self, device_id):
        super().__init__(device_id)
        self.valve_set_id = NOT_AVAILABLE
        self.valve_set_state = NOT_AVAILABLE
        self.valve_set_last_error_code = NOT_AVAILABLE
        self.valves = {}

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "VALVE_SET":
            self.valve_set_id = service_id
            self._set(attributes, "valve_set_state", "state")
            self._set(attributes, "valve_set_last_error_code", "lastErrorCode")
        elif service_type == "VALVE":
            valve = dict(self.valves.get(service_id) or {
                "id": service_id,
                "activity": NOT_AVAILABLE,
                "last_error_code": NOT_AVAILABLE,
                "name": NOT_AVAILABLE,
                "state": NOT_AVAILABLE,
            })
            for name, api_name in (("activity", "activity"), ("last_error_code", "lastErrorCode"), ("name", "name"), ("state", "state")):
                if api_name in attributes:
                    valve[name] = _value(attributes[api_name])
            # replaced instead of modified as it can be read by the MQTT thread
            self.valves = {**self.valves, service_id: valve}

    def _service_id(self, control_type, params):
        if control_type == "VALVE_SET_CONTROL":
            return None if self.valve_set_id == NOT_AVAILABLE else self.valve_set_id
        if params["valve_id"] not in self.valves:
            raise ValueError(f"valve {params['valve_id']} doesn't exist")
        return params["valve_id"]


class WaterControl(Device):
    type = "WATER_CONTROL"
    commands = {
        "start_seconds_to_override": ("VALVE_CONTROL", "START_SECONDS_TO_OVERRIDE", ("duration",)),
        "stop_until_next_task": ("VALVE_CONTROL", "STOP_UNTIL_NEXT_TASK", ()),
        "pause": ("VALVE_CONTROL", "PAUSE", ()),
        "unpause": ("VALVE_CONTROL", "UNPAUSE", ()),
    }

    def __init__(self, device_id):
        super().__init__(device_id)
        self.valve_set_id = NOT_AVAILABLE
        self.valve_id = NOT_AVAILABLE
        self.valve_activity = NOT_AVAILABLE
        self.valve_name = NOT_AVAILABLE
        self.valve_state = NOT_AVAILABLE
        self.last_error_code = NOT_AVAILABLE

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "VALVE_SET":
            self.valve_set_id = service_id
        elif service_type == "VALVE":
            self.valve_id = service_id
            self._set(attributes, "valve_activity", "activity")
            self._set(attributes, "valve_name", "name")
            self._set(attributes, "valve_state", "state")
            self._set(attributes, "last_error_code", "lastErrorCode")

    def _service_id(self, control_type, params):
        return None if self.valve_id == NOT_AVAILABLE else self.valve_id


class SoilSensor(Device):
    type = "SOIL_SENSOR"

    def __init__(self, device_id):
        super().__init__(device_id)
        self.soil_humidity = NOT_AVAILABLE
        self.soil_temperature = NOT_AVAILABLE

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "SENSOR":
            self._set(attributes, "soil_humidity", "soilHumidity")
            self._set(attributes, "soil_temperature", "soilTemperature")


class Sensor(Device):
    type = "SENSOR"

    def __init__(self, device_id):
        super().__init__(device_id)
        self.ambient_temperature = NOT_AVAILABLE
        self.light_intensity = NOT_AVAILABLE
        self.soil_humidity = NOT_AVAILABLE
        self.soil_temperature = NOT_AVAILABLE

    def _update_service(self, service_type, service_id, attributes):
        if service_type == "SENSOR":
            self._set(attributes, "ambient_temperature", "ambientTemperature")
            self._set(attributes, "light_intensity", "lightIntensity")
            self._set(attributes, "soil_humidity", "soilHumidity")
            self._set(attributes, "soil_temperature", "soilTemperature")


def _device_id(service_id):
    # service ids can include a suffix: <device id>:<suffix>
    return service_id.split(":")[0]


def _build_device(device_id, services):
    """Create the right device from the list of its services, None if it's not supported (gateway...)"""
    types = [service["type"] for service in services]
    if "MOWER" in types:
        device = Mower(device_id)
    elif "SENSOR" in types:
        sensor = next(service for service in services if service["type"] == "SENSOR")
        device = Sensor(device_id) if "ambientTemperature" in (sensor.get("attributes") or {}) else SoilSensor(device_id)
    elif "POWER_SOCKET" in types:
        device = PowerSocket(device_id)
    elif "VALVE" in types:
        device = SmartIrrigationControl(device_id) if types.count("VALVE") > 1 else WaterControl(device_id)
    else:
        return None
    for service in services:
        device.update(service)
    return device


class GardenaClient:
    """Keeps the devices of the location up to date and sends them commands.

    on_status(connected) and on_device_update(device) are called from the event loop.
    on_status(True) is called on each connection, on_status(False) only when the connection is lost for a while.
    """

    def __init__(self, client_id, client_secret, on_status, on_device_update):
        self.devices = {}
        self._client_id = client_id
        self._client_secret = client_secret
        self._on_status = on_status
        self._on_device_update = on_device_update
        self._session = None
        self._token = None
        self._token_expiration = 0
        self._token_lock = asyncio.Lock()
        self._location_id = None
        self._api_answered = False
        self._disconnection_timer = None

    async def run(self):
        """Stay connected until the task is cancelled"""
        try:
            await self._run()
        finally:
            if self._disconnection_timer is not None:
                self._disconnection_timer.cancel()
                self._report_disconnection()

    async def _run(self):
        failures = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as self._session:
            while True:
                self._api_answered = False
                rate_limited = False
                self._connection_start = None
                try:
                    await self._connect_and_listen()
                    logger.info("Connection closed by Gardena")
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
                    logger.warning("Connection to Gardena failed: %s", type(error).__name__)
                except GardenaError as error:
                    rate_limited = error.status == 429
                    logger.error("Gardena error: %s", error)
                except Exception:
                    logger.exception("Unexpected error in Gardena connection")

                if self._connection_start is not None and time.monotonic() - self._connection_start >= HEALTHY_CONNECTION_DURATION:
                    failures = 0
                    logger.info("Connect to Gardena again")
                    continue
                if rate_limited:
                    delay = RETRY_DELAY_MAX
                else:
                    delay = min(RETRY_DELAY_MIN * 2 ** min(failures, 10), RETRY_DELAY_MAX if self._api_answered else RETRY_DELAY_MAX_UNREACHABLE)
                failures += 1
                logger.info("Next connection to Gardena in %s seconds", delay)
                await asyncio.sleep(delay)

    async def execute(self, device, command, params):
        """Send a command to a device.

        A success means that the Gardena gateway accepted the command, not that the device executed it.
        """
        control_type, api_command, _ = device.commands[command]
        service_id = device._service_id(control_type, params)
        if service_id is None:
            raise GardenaError("the device didn't provide the id of its service yet")
        attributes = {"command": api_command}
        if "duration" in params:
            attributes["seconds"] = params["duration"]
        await self._request("PUT", f"/command/{quote(service_id, safe=':')}", {
            "id": str(uuid.uuid4()),
            "type": control_type,
            "attributes": attributes,
        })

    async def revoke_token(self):
        """To be called once run() is stopped"""
        if self._token is None:
            return
        token, self._token = self._token, None
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.post(f"{AUTHENTICATION_HOST}/v1/oauth2/revoke", headers={"Authorization": f"Bearer {token}"}, data={"token": token}):
                pass

    async def _connect_and_listen(self):
        # Devices are read again on each connection: Gardena closes the websocket when a device is added
        if self._location_id is None:
            self._location_id = await self._get_location_id()
        await self._load_devices()

        response = await self._request("POST", "/websocket", {
            "id": str(uuid.uuid4()),
            "type": "WEBSOCKET",
            "attributes": {"locationId": self._location_id},
        })
        try:
            websocket = await self._session.ws_connect(response["data"]["attributes"]["url"], heartbeat=PING_INTERVAL)
        except aiohttp.WSServerHandshakeError as error:
            # the original message includes the url, which gives access to the websocket
            raise GardenaError(f"websocket refused with status {error.status}") from None

        async with websocket:
            self._connection_start = time.monotonic()
            if self._disconnection_timer is not None:
                self._disconnection_timer.cancel()
                self._disconnection_timer = None
            self._on_status(True)
            try:
                async for message in websocket:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        self._handle_message(message.data)
            finally:
                self._disconnection_timer = asyncio.get_running_loop().call_later(DISCONNECTION_GRACE_PERIOD, self._report_disconnection)

    def _report_disconnection(self):
        self._disconnection_timer = None
        self._on_status(False)

    async def _get_location_id(self):
        locations = (await self._request("GET", "/locations")).get("data") or []
        if not locations:
            raise GardenaError("no location found, the smart system has to be set up in the GARDENA app first")
        return locations[0]["id"]

    async def _load_devices(self):
        try:
            included = (await self._request("GET", f"/locations/{quote(self._location_id)}")).get("included") or []
        except GardenaError as error:
            if error.status == 404:
                self._location_id = None
            raise
        services = {}
        for item in included:
            if item["type"] != "DEVICE":
                services.setdefault(_device_id(item["id"]), []).append(item)
        devices = {}
        for device_id, device_services in services.items():
            device = _build_device(device_id, device_services)
            if device is not None:
                devices[device_id] = device
        # replaced instead of modified as it can be read by the MQTT thread
        self.devices = devices
        logger.info("%d Gardena device(s) found", len(devices))

    def _handle_message(self, text):
        try:
            service = json.loads(text)
            device = self.devices.get(_device_id(service["id"]))
            if device is None or service["type"] in ("LOCATION", "DEVICE"):
                return
            device.update(service)
            self._on_device_update(device)
        except Exception:
            # an unexpected message must not close the connection
            logger.exception("Gardena message ignored")

    async def _request(self, method, path, data=None):
        token = await self._get_token()
        try:
            return await self._request_with_token(method, path, data, token)
        except GardenaError as error:
            if error.status != 401:
                raise
        # the token was refused before its expiration, try once with a new one
        if self._token == token:
            self._token = None
        return await self._request_with_token(method, path, data, await self._get_token())

    async def _request_with_token(self, method, path, data, token):
        headers = {
            "Authorization": f"Bearer {token}",
            "Authorization-Provider": "husqvarna",
            "X-Api-Key": self._client_id,
        }
        body = None
        if data is not None:
            headers["Content-Type"] = "application/vnd.api+json"
            body = json.dumps({"data": data})
        async with self._session.request(method, f"{SMART_HOST}/v2{path}", headers=headers, data=body) as response:
            return await self._read(response)

    async def _get_token(self):
        async with self._token_lock:
            if self._token is None or time.monotonic() >= self._token_expiration:
                async with self._session.post(f"{AUTHENTICATION_HOST}/v1/oauth2/token", data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                }) as response:
                    answer = await self._read(response, "authentication failed: ")
                self._token = answer["access_token"]
                self._token_expiration = time.monotonic() + answer.get("expires_in", 3600) - 60
            return self._token

    async def _read(self, response, error_prefix=""):
        self._api_answered = True
        text = await response.text()
        try:
            answer = json.loads(text) if text else {}
        except ValueError:
            answer = {}
        if response.status < 400:
            return answer

        reason = response.reason
        if isinstance(answer, dict):
            if answer.get("errors"):
                error = answer["errors"][0]
                reason = " - ".join(error[key] for key in ("title", "detail") if error.get(key)) or reason
            else:
                reason = answer.get("message") or answer.get("error_description") or reason
        if response.status == 403:
            reason = f"{reason} (are Authentication API and GARDENA smart system API connected to your application?)"
        raise GardenaError(f"{error_prefix}{response.status} {reason}", response.status)
