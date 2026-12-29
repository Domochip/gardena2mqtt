import asyncio
import logging
import time
import os
import signal
from threading import Thread
import json
from gardena_client import GardenaClient
import paho.mqtt.client as mqtt

# Home Assistant publishes "online" on this topic when it starts
HOMEASSISTANT_STATUS_TOPIC = "homeassistant/status"

# publish a device and all its entities in a single message
# topicbase replaces ~ in topics, it has to be defined in each component as Home Assistant refuses it at device level
# options are shared by all the components
def publish_hass_discovery_device(object_id, topicbase, device, components, **options):
    mqttclient.publish(f"{homeassistantdiscoverytopic}/device/{object_id}/config", json.dumps({
        "device": device,
        "origin": {
            "name": "gardena2mqtt",
            "sw_version": versionnumber,
            "support_url": "https://github.com/Domochip/gardena2mqtt"
        },
        **options,
        "components": {name: {"~": topicbase, **component} for name, component in components.items()}
    }))

def publish_hass_discovery_gardena2mqtt():
    publish_hass_discovery_device(
        "gardena2mqtt",
        mqttprefix,
        {
            "name": "Gardena2MQTT",
            "manufacturer": "Domochip",
            "sw_version": versionnumber,
            "identifiers": ["gardena2mqtt"]
        },
        {
            "connectivity": {
                "platform": "binary_sensor",
                "name": "Connectivity",
                "unique_id": "gardena2mqtt_connectivity",
                "state_topic": "~/connected",
                "device_class": "connectivity",
                "entity_category": "diagnostic",
                "value_template": "{{ iif(int(value) > 0, 'ON', 'OFF') }}"
            }
        }
    )

# Gardena mower state and activity -> Home Assistant activity ("none" is displayed as unknown)
MOWER_ACTIVITY_TEMPLATE = (
    "{% set activity = value_json.activity %}"
    "{% if value_json.state == 'ERROR' %}error"
    "{% elif activity in ['OK_CUTTING','OK_CUTTING_TIMER_OVERRIDDEN','OK_LEAVING','INITIATE_NEXT_ACTION','SEARCHING_FOR_SATELLITES'] %}mowing"
    "{% elif activity == 'OK_SEARCHING' %}returning"
    "{% elif activity == 'OK_CHARGING' or activity.startswith('PARKED_') %}docked"
    "{% elif activity in ['PAUSED','PAUSED_IN_CS','STOPPED_IN_GARDEN'] %}paused"
    "{% else %}none{% endif %}"
)

# last_error_code is only relevant when state is WARNING or ERROR
MOWER_ERROR_TEMPLATE = (
    "{% if value_json.state not in ['WARNING','ERROR'] or value_json.last_error_code == 'NO_MESSAGE' %}No error"
    "{% else %}{{ value_json.last_error_code | replace('_', ' ') | capitalize }}{% endif %}"
)

def publish_hass_discovery_mower(device):
    publish_hass_discovery_device(
        f"gardena2mqtt_{device.serial}",
        f"{mqttprefix}/{device.name}",
        {
            "name": device.name,
            "manufacturer": "Gardena",
            "model": "GARDENA smart Mower",
            "serial_number": str(device.serial),
            "identifiers": [device.serial, device.id],
            "via_device": "gardena2mqtt"
        },
        {
            # no pause as Gardena can't pause a mower remotely
            "lawn_mower": {
                "platform": "lawn_mower",
                "name": "Lawn Mower",
                "unique_id": device.serial,
                "activity_state_topic": "~",
                "activity_value_template": MOWER_ACTIVITY_TEMPLATE,
                "dock_command_topic": "~/control",
                "dock_command_template": '{"command":"park_until_next_task"}',
                "start_mowing_command_topic": "~/control",
                "start_mowing_command_template": json.dumps({"command": "start_seconds_to_override", "duration": homeassistantmowingduration * 60})
            },
            "resume_schedule": {
                "platform": "button",
                "name": "Resume schedule",
                "unique_id": f"{device.serial}_resume_schedule",
                "icon": "mdi:calendar-clock",
                "command_topic": "~/control",
                "payload_press": '{"command":"start_dont_override"}'
            },
            "park_until_further_notice": {
                "platform": "button",
                "name": "Park until further notice",
                "unique_id": f"{device.serial}_park_until_further_notice",
                "icon": "mdi:parking",
                "command_topic": "~/control",
                "payload_press": '{"command":"park_until_further_notice"}'
            },
            "error": {
                "platform": "sensor",
                "name": "Error",
                "unique_id": f"{device.serial}_error",
                "icon": "mdi:alert-circle-outline",
                "entity_category": "diagnostic",
                "value_template": MOWER_ERROR_TEMPLATE
            },
            # radio link between the Gardena gateway and the mower
            "connectivity": {
                "platform": "binary_sensor",
                "name": "Connectivity",
                "unique_id": f"{device.serial}_connectivity",
                "device_class": "connectivity",
                "entity_category": "diagnostic",
                "value_template": "{{ {'ONLINE': 'ON', 'OFFLINE': 'OFF'}.get(value_json.rf_link_state) }}"
            },
            "battery": {
                "platform": "sensor",
                "name": "Battery",
                "unique_id": f"{device.serial}_battery",
                "device_class": "battery",
                "unit_of_measurement": "%",
                "value_template": "{{ value_json.battery_level }}"
            }
        },
        state_topic="~",
        availability={
            "topic": f"{mqttprefix}/connected",
            "value_template": "{{ iif(int(value) > 1, 'online', 'offline') }}"
        }
    )

def publish_hass_discovery(device):
    match device.type:
        case "MOWER":
            publish_hass_discovery_mower(device)
        case _:
            # todo
            pass

# remove what was published and subscribed for a device before it was renamed
def clean_renamed_device(device):
    topic = f"{mqttprefix}/{device.name}"
    previoustopic = devicetopics.get(device.id)
    devicetopics[device.id] = topic
    # the previous name could have been given to another device
    if previoustopic in (None, *devicetopics.values()):
        return
    mqttclient.publish(previoustopic, None, 0, True)
    mqttclient.unsubscribe(f"{previoustopic}/control")
    subscribedtopics.discard(f"{previoustopic}/control")

def publish_device(device):
    clean_renamed_device(device)
    infos = {"datetime":time.strftime("%Y-%m-%d %H:%M:%S")}
    infos.update(device.infos())
    # retained so that Home Assistant gets the state of the entities it just discovered
    mqttclient.publish(f"{mqttprefix}/{device.name}", json.dumps(infos), 0, True)

def publish_everything():
    for device in gardenaclient.devices.values():
        if homeassistant:
            publish_hass_discovery(device)
        publish_device(device)

# subscribe to the control topic of a device, return False if it was already done
# (subscribing again would make the broker send retained commands again)
def subscribe_device(device):
    topic = f"{mqttprefix}/{device.name}/control"
    if topic in subscribedtopics:
        return False
    subscribedtopics.add(topic)
    mqttclient.subscribe(topic)
    return True

def subscribe_everything():
    for device in gardenaclient.devices.values():
        subscribe_device(device)


# callback when the broker responds to our connection request.
def on_mqtt_connect(client, userdata, flags, reason_code, properties):
    global mqttclientconnected
    mqttclientconnected = True
    logging.info("Connected to MQTT host")
    if homeassistant:
        publish_hass_discovery_gardena2mqtt()
        mqttclient.subscribe(HOMEASSISTANT_STATUS_TOPIC)
    subscribedtopics.clear()
    subscribe_everything()
    if not smartsystemclientconnected:
        mqttclient.publish(f"{mqttprefix}/connected", "1", 0, True)
    else:
        mqttclient.publish(f"{mqttprefix}/connected", "2", 0, True)
        publish_everything()


# callback when the client disconnects from the broker.
def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    global mqttclientconnected
    mqttclientconnected = False
    logging.info("Disconnected from MQTT host")
    
# callback when a message has been received on a topic that the client subscribes to.
def on_mqtt_message(client, userdata, msg):

    # Home Assistant forgets discovered entities when it restarts
    if msg.topic == HOMEASSISTANT_STATUS_TOPIC:
        if msg.payload == b'online':
            logging.info('Home Assistant started, publish discovery')
            publish_hass_discovery_gardena2mqtt()
            publish_everything()
        return

    splittedTopic = msg.topic.split('/')
    splittedTopic[len(splittedTopic)-1] = 'result'
    resultTopic = '/'.join(splittedTopic)

    try:
        decodedPayload = msg.payload.decode('utf-8')
    except:
        logging.error('Message skipped: payload %s is not valid on topic %s', msg.payload.hex(), msg.topic)
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"Message ignored as payload can't be decoded", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":msg.payload.hex()}, ensure_ascii=False))
        return

    # looking for the right device
    thisDevice = None
    for device in gardenaclient.devices.values():
        if msg.topic == f"{mqttprefix}/{device.name}/control":
            thisDevice = device

    if thisDevice is None:
        logging.error(f'No device found for topic {msg.topic}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"device not found", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    # parse payload
    try:
        parsedPayload = json.loads(decodedPayload)
    except:
        logging.error(f'Incorrect JSON received : {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"Incorrect JSON received", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    if not isinstance(parsedPayload, dict) or 'command' not in parsedPayload:
        logging.error(f'command missing in payload received : {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"command missing in payload received", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    if not type(parsedPayload['command']) is str:
        logging.error(f'Incorrect command in payload received : {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"Incorrect command in payload received", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    # looking for the command requested
    if parsedPayload['command'] not in thisDevice.commands:
        logging.error(f'command received doesn\'t exists for this device: {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"command received doesn\'t exists for this device", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    # looking for required params
    params = {}
    for paramName in thisDevice.commands[parsedPayload['command']][2]:
        if paramName not in parsedPayload:
            logging.error(f'The parameter {paramName} is missing. command can\'t be executed')
            mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":f'The parameter {paramName} is missing. command can\'t be executed', "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
            return
        params[paramName] = parsedPayload[paramName]

    # Gardena only accepts durations which are a positive multiple of 60
    if 'duration' in params and (type(params['duration']) is not int or params['duration'] <= 0 or params['duration'] % 60 != 0):
        logging.error(f'Incorrect duration in payload received : {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"duration must be a positive multiple of 60", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    # run the command in the event loop of the main thread
    try:
        asyncio.run_coroutine_threadsafe(gardenaclient.execute(thisDevice, parsedPayload['command'], params), eventloop).result(30)
    except Exception:
        logging.exception(f'execution of the command failed: {decodedPayload}')
        mqttclient.publish(resultTopic, json.dumps({"result":"error", "reason":"execution of the command failed", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":decodedPayload}, ensure_ascii=False))
        return

    mqttclient.publish(resultTopic, json.dumps({"result":"success", "datetime":time.strftime("%Y-%m-%d %H:%M:%S"), "request":parsedPayload}, ensure_ascii=False))

def on_ws_status_changed(status):
    global smartsystemclientconnected
    logging.info(f'WebSocket status : {status}')
    smartsystemclientconnected = status
    if mqttclientconnected:
        mqttclient.publish(f"{mqttprefix}/connected", ("2" if smartsystemclientconnected else "1"), 0, True)
        if status:
            # devices could have been added since last connection
            subscribe_everything()
            publish_everything()

def on_device_update(device):
    print(f"The device {device.name} has been updated !")
    if mqttclientconnected:
        # a new subscription means that the device has been renamed
        if subscribe_device(device) and homeassistant:
            publish_hass_discovery(device)
        publish_device(device)

def shutdown(signum=None, frame=None):
    eventloop.stop()





if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s: %(message)s", level=logging.INFO, datefmt="%H:%M:%S")

    versionnumber = '1.6.0'

    logging.info(f'===== gardena2mqtt v{versionnumber} =====')

    # devmode is used to start container but not the code itself, then you can connect interactively and run this script by yourself
    # docker exec -it gardena2mqtt /bin/sh
    if os.getenv("DEVMODE", 0) == "1":
        logging.info('DEVMODE mode : press Enter to continue')
        try:
            input()
            logging.info('')
        except EOFError as e:
            # EOFError means we're not in interactive so loop forever
            while 1:
                time.sleep(3600)

    gardenaclientid = os.getenv("GARDENA_CLIENT_ID")
    gardenaclientsecret = os.getenv("GARDENA_CLIENT_SECRET")
    mqttprefix = os.getenv("MQTT_PREFIX", "gardena2mqtt")
    mqtthost = os.getenv("MQTT_HOST", "localhost")
    mqttport = int(os.getenv("MQTT_PORT", 1883))
    mqttclientid = os.getenv("MQTT_CLIENTID", "gardena2mqtt")
    mqttuser = os.getenv("MQTT_USER")
    mqttpassword = os.getenv("MQTT_PASSWORD")
    homeassistant = os.getenv("HOMEASSISTANT", "1").strip().lower() not in ("", "0", "false", "no", "off")
    homeassistantdiscoverytopic = os.getenv("HOMEASSISTANT_DISCOVERY_TOPIC", "homeassistant")
    homeassistantmowingduration = int(os.getenv("HOMEASSISTANT_MOWING_DURATION", 60))
    if homeassistantmowingduration <= 0:
        logging.error('HOMEASSISTANT_MOWING_DURATION must be a positive number of minutes')
        exit(1)


    logging.info('===== Prepare MQTT Client =====')
    mqttclient = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, mqttclientid)
    mqttclient.username_pw_set(mqttuser, mqttpassword)
    mqttclient.on_connect = on_mqtt_connect
    mqttclient.on_disconnect = on_mqtt_disconnect
    mqttclient.on_message = on_mqtt_message
    mqttclient.will_set(f"{mqttprefix}/connected", "0", 0, True)
    mqttthread = Thread(target=mqttclient.loop_forever)

    mqttclientconnected = False
    subscribedtopics = set()
    devicetopics = {}


    logging.info('===== Prepare SmartSystem Client =====')
    if not gardenaclientid or not gardenaclientsecret:
        logging.error('GARDENA_CLIENT_ID and GARDENA_CLIENT_SECRET are required')
        exit(1)
    gardenaclient = GardenaClient(gardenaclientid, gardenaclientsecret, on_ws_status_changed, on_device_update)
    eventloop = asyncio.new_event_loop()

    # register signal handlers to stop the container
    eventloop.add_signal_handler(signal.SIGINT, shutdown)
    eventloop.add_signal_handler(signal.SIGTERM, shutdown)

    smartsystemclientconnected = False


    logging.info('===== Connection To MQTT Broker =====')
    mqttclient.connect(mqtthost, mqttport)
    mqttthread.start()

    # Wait up to 5 seconds for MQTT connection
    for i in range(50):
        if mqttclientconnected:
            break
        time.sleep(0.1)

    if not mqttclientconnected:
        logging.error('Failed to connect to MQTT broker')
        exit(1)


    logging.info('===== Connection To Gardena SmartSystem =====')
    gardenatask = eventloop.create_task(gardenaclient.run())

    # mqtt is running in a separate Thread and now main one is executing gardenaclient in event loop (waiting for a stop)
    eventloop.run_forever()

    # stop the gardena client
    gardenatask.cancel()
    try:
        eventloop.run_until_complete(gardenatask)
    except asyncio.CancelledError:
        pass
    try:
        eventloop.run_until_complete(gardenaclient.revoke_token())
    except Exception:
        logging.warning('Unable to revoke the Gardena token')

    eventloop.close()

    if mqttclientconnected:
        mqttclient.publish(f"{mqttprefix}/connected", "0", 0, True)
    mqttclient.disconnect()
    mqttthread.join()
