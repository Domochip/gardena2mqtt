"""Run with: python -m unittest discover tests"""
import asyncio
import logging
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gardena_client
from fake_gardena import FakeGardena, common, v


class GardenaClientTest(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.fake = FakeGardena()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self.patch(SMART_HOST=self.fake.url, AUTHENTICATION_HOST=self.fake.url, RETRY_DELAY_MIN=0.01)
        self.status = []
        self.updates = []
        self.client = self.new_client("secret")

    def patch(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(gardena_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def new_client(self, secret):
        return gardena_client.GardenaClient("id", secret, self.status.append, self.updates.append)

    async def start(self):
        self.task = asyncio.create_task(self.client.run())
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def wait(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.01)

    async def connect(self):
        await self.start()
        await self.wait(lambda: self.status[-1:] == [True] and self.fake.websockets)

    async def test_devices(self):
        await self.connect()
        self.assertEqual({device.name: device.type for device in self.client.devices.values()}, {
            "MySileno": "MOWER", "Socket": "POWER_SOCKET", "Irrigation": "SMART_IRRIGATION_CONTROL",
            "Water": "WATER_CONTROL", "Sensor": "SENSOR", "Soil": "SOIL_SENSOR"})

    async def test_partial_updates(self):
        await self.connect()
        await self.fake.send({"id": "mower:m", "type": "MOWER", "attributes": {"activity": v("OK_CUTTING")}})
        await self.fake.send({"id": "irrigation:1", "type": "VALVE", "attributes": {"activity": v("MANUAL_WATERING"), "lastErrorCode": None}})
        await self.wait(lambda: len(self.updates) == 2)
        mower = self.client.devices["mower"]
        self.assertEqual((mower.activity, mower.state, mower.operating_hours), ("OK_CUTTING", "OK", 12))
        self.assertEqual(self.client.devices["irrigation"].valves["irrigation:1"], {
            "id": "irrigation:1", "activity": "MANUAL_WATERING", "last_error_code": "N/A", "name": "Lawn", "state": "OK"})

    async def test_unexpected_messages_keep_connection(self):
        await self.connect()
        for message in ("not json", "[]", {"type": "MOWER"}, {"id": "unknown", "type": "MOWER"}, {"id": "loc", "type": "LOCATION"}):
            await self.fake.send(message)
        await self.fake.send(common("mower", "Renamed"))
        await self.wait(lambda: self.updates)
        self.assertEqual([device.name for device in self.updates], ["Renamed"])
        self.assertEqual(self.status, [True])

    async def test_commands(self):
        await self.connect()
        seconds = {"command": "START_SECONDS_TO_OVERRIDE", "seconds": 60}
        for device_id, command, params, expected in (
            ("mower", "start_seconds_to_override", {"duration": 60}, ("mower:m", "MOWER_CONTROL", seconds)),
            ("mower", "park_until_further_notice", {}, ("mower:m", "MOWER_CONTROL", {"command": "PARK_UNTIL_FURTHER_NOTICE"})),
            ("socket", "start_override", {}, ("socket", "POWER_SOCKET_CONTROL", {"command": "START_OVERRIDE"})),
            ("water", "start_seconds_to_override", {"duration": 60}, ("water", "VALVE_CONTROL", seconds)),
            ("irrigation", "start_seconds_to_override", {"duration": 60, "valve_id": "irrigation:2"}, ("irrigation:2", "VALVE_CONTROL", seconds)),
            ("irrigation", "stop_all_valves", {}, ("irrigation", "VALVE_SET_CONTROL", {"command": "STOP_UNTIL_NEXT_TASK"})),
        ):
            with self.subTest(command=command, device=device_id):
                await self.client.execute(self.client.devices[device_id], command, params)
                self.assertEqual(self.fake.commands[-1], expected)

    async def test_command_errors(self):
        await self.connect()
        with self.assertRaises(ValueError):
            await self.client.execute(self.client.devices["irrigation"], "pause", {"valve_id": "water"})
        self.fake.failures[("PUT", "/v2/command/mower:m")] = [502]
        with self.assertRaisesRegex(gardena_client.GardenaError, "502 fake error"):
            await self.client.execute(self.client.devices["mower"], "start_dont_override", {})
        self.assertEqual(self.fake.commands, [])

    async def test_refused_token_is_renewed(self):
        await self.connect()
        self.fake.valid_token = "revoked by Gardena"
        await self.client.execute(self.client.devices["mower"], "start_dont_override", {})
        self.assertEqual((self.fake.tokens, len(self.fake.commands)), (2, 1))

    async def test_reconnection_finds_new_devices(self):
        await self.connect()
        self.fake.services += [common("socket2", "New"), {"id": "socket2", "type": "POWER_SOCKET", "attributes": {}}]
        await self.fake.websockets[-1].close()
        await self.wait(lambda: self.status == [True, True])
        self.assertIn("socket2", self.client.devices)
        # locations and token are kept: a reconnection costs 2 requests
        self.assertEqual((self.fake.count("GET", "/v2/locations"), self.fake.tokens), (1, 1))

    async def test_immediate_reconnection_after_healthy_connection(self):
        self.patch(HEALTHY_CONNECTION_DURATION=0, RETRY_DELAY_MIN=60)
        await self.connect()
        await self.fake.websockets[-1].close()
        # would time out with a delay
        await self.wait(lambda: len(self.status) == 2)
        self.assertEqual(self.status, [True, True])

    async def test_failed_reconnection_is_delayed(self):
        self.patch(HEALTHY_CONNECTION_DURATION=0, RETRY_DELAY_MIN=10)
        self.fake.failures[("GET", "/v2/locations/loc")] = [None] + [502] * 3
        real_connect = self.client._connect_and_listen

        async def connect():
            if self.fake.websockets:
                return await real_connect()
            closing = asyncio.create_task(self.close_when_connected())
            await real_connect()
            await closing

        with mock.patch.object(self.client, "_connect_and_listen", connect):
            self.assertEqual(await self.delays(3), [10, 20, 40])

    async def close_when_connected(self):
        await self.wait(lambda: self.fake.websockets)
        await self.fake.websockets[-1].close()

    async def test_long_disconnection_is_reported_once(self):
        self.patch(DISCONNECTION_GRACE_PERIOD=0.2, RETRY_DELAY_MIN=0.1, RETRY_DELAY_MAX=0.1)
        await self.connect()
        self.fake.failures[("GET", "/v2/locations/loc")] = [502] * 6
        await self.fake.websockets[-1].close()
        await asyncio.sleep(0.1)
        self.assertEqual(self.status, [True])
        await self.wait(lambda: len(self.status) == 3)
        await asyncio.sleep(0.3)
        self.assertEqual(self.status, [True, False, True])

    async def test_recovers_from_api_errors(self):
        self.fake.failures = {("GET", "/v2/locations"): [500], ("GET", "/v2/locations/loc"): [502], ("POST", "/v2/websocket"): [403]}
        await self.connect()
        self.assertEqual(self.status, [True])

    async def test_silent_connection_is_kept(self):
        self.patch(REQUEST_TIMEOUT=0.5, PING_INTERVAL=0.2)
        await self.connect()
        await asyncio.sleep(1.5)
        self.assertEqual((self.status, len(self.fake.websockets)), ([True], 1))

    async def delays(self, count):
        """Delays used by run(), without waiting for them"""
        delays = []
        real_sleep = asyncio.sleep

        async def sleep(delay):
            if delay > 0.05:
                delays.append(delay)
            await real_sleep(0)

        with mock.patch.object(gardena_client.asyncio, "sleep", sleep):
            await self.start()
            async with asyncio.timeout(20):
                while len(delays) < count:
                    await real_sleep(0.001)
            await self.stop()
        return delays[:count]

    async def test_delay_when_api_refuses(self):
        self.patch(RETRY_DELAY_MIN=10)
        self.client = self.new_client("wrong")
        self.assertEqual(await self.delays(10), [10, 20, 40, 80, 160, 320, 640, 1280, 1800, 1800])

    async def test_delay_when_rate_limited(self):
        self.patch(RETRY_DELAY_MIN=10)
        self.fake.failures[("GET", "/v2/locations")] = [429]
        self.assertEqual(await self.delays(1), [1800])

    async def test_delay_when_unreachable(self):
        self.patch(RETRY_DELAY_MIN=10)
        with mock.patch.object(gardena_client.aiohttp.ClientSession, "post", side_effect=gardena_client.aiohttp.ClientConnectionError):
            self.assertEqual(await self.delays(5), [10, 20, 40, 60, 60])

    async def test_revoke_token(self):
        await self.connect()
        await self.stop()
        self.assertEqual(self.status, [True, False])
        await self.client.revoke_token()
        self.assertEqual(self.fake.count("POST", "/revoke"), 1)


if __name__ == "__main__":
    unittest.main()
