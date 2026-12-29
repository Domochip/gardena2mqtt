"""Run with: python -m unittest discover tests"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gardena2mqtt
from gardena_client import Mower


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


if __name__ == "__main__":
    unittest.main()
