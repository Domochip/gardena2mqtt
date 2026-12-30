"""Run with: python -m unittest discover tests"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gardena2mqtt
from fake_gardena import default_services
from gardena_client import Mower, _build_device, _device_id


class RenamedDeviceTest(unittest.TestCase):

    def setUp(self):
        self.mqttclient = mock.Mock()
        # globals initialized when gardena2mqtt is started
        patcher = mock.patch.multiple(
            gardena2mqtt, create=True, mqttclient=self.mqttclient, mqttclientconnected=True, mqttprefix="gardena2mqtt",
            homeassistant=False, subscribedtopics=set(), devicetopics={})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mower = self.new_mower("mower", "Old")

    def new_mower(self, device_id, name):
        mower = Mower(device_id)
        mower.name = name
        gardena2mqtt.on_device_update(mower)
        return mower

    def rename(self, device, name):
        self.mqttclient.reset_mock()
        device.name = name
        gardena2mqtt.on_device_update(device)

    def test_previous_topics_are_removed(self):
        self.rename(self.mower, "New")
        self.mqttclient.subscribe.assert_called_once_with("gardena2mqtt/New/control")
        self.mqttclient.unsubscribe.assert_called_once_with("gardena2mqtt/Old/control")
        self.mqttclient.publish.assert_any_call("gardena2mqtt/Old", None, 0, True)
        self.assertEqual(gardena2mqtt.subscribedtopics, {"gardena2mqtt/New/control"})

    def test_update_without_renaming(self):
        self.rename(self.mower, "Old")
        self.mqttclient.unsubscribe.assert_not_called()
        self.assertEqual(self.mqttclient.publish.call_count, 1)

    def test_name_given_to_another_device(self):
        other = self.new_mower("other", "Other")
        self.rename(other, "Old")
        self.rename(self.mower, "New")
        self.mqttclient.unsubscribe.assert_not_called()
        self.assertEqual(self.mqttclient.publish.call_count, 1)


class DiscoveryTest(unittest.TestCase):

    def setUp(self):
        self.mqttclient = mock.Mock()
        patcher = mock.patch.multiple(
            gardena2mqtt, create=True, mqttclient=self.mqttclient, mqttclientconnected=True, mqttprefix="gardena2mqtt",
            homeassistant=True, homeassistantdiscoverytopic="homeassistant", homeassistantmowingduration=60,
            homeassistantwateringduration=30, versionnumber="0", subscribedtopics=set(), devicetopics={}, discoverypayloads={})
        patcher.start()
        self.addCleanup(patcher.stop)
        services = {}
        for service in default_services():
            if service["type"] != "DEVICE":
                services.setdefault(_device_id(service["id"]), []).append(service)
        devices = [_build_device(device_id, device_services) for device_id, device_services in services.items()]
        self.devices = {device.id: device for device in devices if device is not None}

    def discovery(self, device):
        """Last discovery published by an update of the device, None if there is none"""
        self.mqttclient.reset_mock()
        gardena2mqtt.on_device_update(device)
        payloads = [call.args[1] for call in self.mqttclient.publish.call_args_list if call.args[0].startswith("homeassistant/device/")]
        return json.loads(payloads[-1]) if payloads else None

    def test_entities(self):
        ids = []
        for device_id, expected in {
            "mower": {"lawn_mower", "resume_schedule", "park_until_further_notice", "error"},
            "socket": {"socket", "error"},
            "water": {"valve", "error"},
            "irrigation": {"stop_all_valves", "error", "valve_1", "error_1", "valve_2", "error_2"},
            "sensor": {"soil_humidity", "soil_temperature", "ambient_temperature", "light_intensity"},
            "soil": {"soil_humidity", "soil_temperature"},
        }.items():
            with self.subTest(device=device_id):
                components = self.discovery(self.devices[device_id])["components"]
                self.assertEqual(set(components), expected | {"connectivity", "battery"})
                ids += [component["unique_id"] for component in components.values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_commands_exist(self):
        for device in self.devices.values():
            for component in self.discovery(device)["components"].values():
                for name, value in component.items():
                    if name.startswith("payload_") or name.endswith("_command_template"):
                        with self.subTest(device=device.type, option=name):
                            request = json.loads(value)
                            self.assertEqual(set(device.commands[request.pop("command")][2]), set(request))

    def test_published_again_only_when_it_changes(self):
        irrigation = self.devices["irrigation"]
        self.assertIsNotNone(self.discovery(irrigation))
        self.assertIsNone(self.discovery(irrigation))
        irrigation.update({"id": "irrigation:1", "type": "VALVE", "attributes": {"name": {"value": "Roses"}}})
        self.assertEqual(self.discovery(irrigation)["components"]["valve_1"]["name"], "Roses")

    def test_no_battery(self):
        self.devices["irrigation"].battery_state = "NO_BATTERY"
        self.assertNotIn("battery", self.discovery(self.devices["irrigation"])["components"])


if __name__ == "__main__":
    unittest.main()
