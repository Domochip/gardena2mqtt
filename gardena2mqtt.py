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
def publish_hass_discovery_device(object_id, topicbase, device, components, onlychanges=False, **options):
    topic = f"{homeassistantdiscoverytopic}/device/{object_id}/config"
    payload = json.dumps({
        "device": device,
        "origin": {
            "name": "gardena2mqtt",
            "sw_version": versionnumber,
            "support_url": "https://github.com/Domochip/gardena2mqtt"
        },
        **options,
        "components": {name: {"~": topicbase, **component} for name, component in components.items()}
    })
    if onlychanges and discoverypayloads.get(topic) == payload:
        return
    discoverypayloads[topic] = payload
    mqttclient.publish(topic, payload)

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

# online when connected to Gardena
def hass_availability():
    return {
        "topic": f"{mqttprefix}/connected",
        "value_template": "{{ iif(int(value) > 1, 'online', 'offline') }}"
    }

# error sensor, the error code is only relevant when state is WARNING or ERROR
def hass_error_component(unique_id, name, state, errorcode):
    return {
        "platform": "sensor",
        "name": name,
        "unique_id": unique_id,
        "icon": "mdi:alert-circle-outline",
        "entity_category": "diagnostic",
        "value_template": (
            f"{{% if {state} not in ['WARNING','ERROR'] or {errorcode} == 'NO_MESSAGE' %}}No error"
            f"{{% else %}}{{{{ {errorcode} | replace('_', ' ') | capitalize }}}}{{% endif %}}"
        )
    }

def hass_measurement_component(device, attribute, name, device_class, unit):
    return {
        "platform": "sensor",
        "name": name,
        "unique_id": f"{device.serial}_{attribute}",
        "device_class": device_class,
        "state_class": "measurement",
        "unit_of_measurement": unit,
        "value_template": f"{{{{ value_json.{attribute} if value_json.{attribute} != 'N/A' else None }}}}"
    }

# valve opened for a set time, params are added to the commands
def hass_valve_component(unique_id, name, activity, params={}, **options):
    return {
        "platform": "valve",
        "name": name,
        "unique_id": unique_id,
        "device_class": "water",
        "command_topic": "~/control",
        "payload_open": json.dumps({"command": "start_seconds_to_override", "duration": homeassistantwateringduration * 60, **params}),
        "payload_close": json.dumps({"command": "stop_until_next_task", **params}),
        "value_template": f"{{{{ {{'CLOSED': 'closed', 'MANUAL_WATERING': 'open', 'SCHEDULED_WATERING': 'open'}}.get({activity}) }}}}",
        **options
    }

def hass_mower_components(device):
    return {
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
        "error": hass_error_component(f"{device.serial}_error", "Error", "value_json.state", "value_json.last_error_code")
    }

def hass_power_socket_components(device):
    return {
        "socket": {
            "platform": "switch",
            "name": "Socket",
            "unique_id": f"{device.serial}_socket",
            "device_class": "outlet",
            "command_topic": "~/control",
            "payload_on": '{"command":"start_override"}',
            "payload_off": '{"command":"stop_until_next_task"}',
            "state_on": "ON",
            "state_off": "OFF",
            "value_template": "{{ {'OFF': 'OFF', 'FOREVER_ON': 'ON', 'TIME_LIMITED_ON': 'ON', 'SCHEDULED_ON': 'ON'}.get(value_json.activity) }}"
        },
        "error": hass_error_component(f"{device.serial}_error", "Error", "value_json.state", "value_json.last_error_code")
    }

def hass_water_control_components(device):
    return {
        "valve": hass_valve_component(f"{device.serial}_valve", "Valve", "value_json.valve_activity"),
        "error": hass_error_component(f"{device.serial}_error", "Error", "value_json.valve_state", "value_json.last_error_code")
    }

def hass_smart_irrigation_control_components(device):
    components = {
        "stop_all_valves": {
            "platform": "button",
            "name": "Close all valves",
            "unique_id": f"{device.serial}_stop_all_valves",
            "icon": "mdi:water-off",
            "command_topic": "~/control",
            "payload_press": '{"command":"stop_all_valves"}'
        },
        "error": hass_error_component(f"{device.serial}_error", "Error", "value_json.valve_set_state", "value_json.valve_set_last_error_code")
    }
    for valve in device.valves.values():
        # valve id is <device id>:<number>
        number = valve["id"].split(":")[-1]
        name = valve["name"] if valve["name"] != "N/A" else f"Valve {number}"
        path = f"value_json.valves['{valve['id']}']"
        components[f"valve_{number}"] = hass_valve_component(
            f"{device.serial}_valve_{number}", name, f"{path}.activity", {"valve_id": valve["id"]},
            # replaces the availability of the device: a valve which is not connected is unavailable
            availability=[
                hass_availability(),
                {"topic": "~", "value_template": f"{{{{ iif({path}.state != 'UNAVAILABLE', 'online', 'offline') }}}}"}
            ],
            availability_mode="all"
        )
        components[f"error_{number}"] = hass_error_component(f"{device.serial}_error_{number}", f"{name} error", f"{path}.state", f"{path}.last_error_code")
    return components

def hass_sensor_components(device):
    components = {
        "soil_humidity": hass_measurement_component(device, "soil_humidity", "Soil humidity", "moisture", "%"),
        "soil_temperature": hass_measurement_component(device, "soil_temperature", "Soil temperature", "temperature", "°C")
    }
    if device.type == "SENSOR":
        components["ambient_temperature"] = hass_measurement_component(device, "ambient_temperature", "Ambient temperature", "temperature", "°C")
        components["light_intensity"] = hass_measurement_component(device, "light_intensity", "Light intensity", "illuminance", "lx")
    return components

HASS_COMPONENTS = {
    "MOWER": hass_mower_components,
    "POWER_SOCKET": hass_power_socket_components,
    "WATER_CONTROL": hass_water_control_components,
    "SMART_IRRIGATION_CONTROL": hass_smart_irrigation_control_components,
    "SENSOR": hass_sensor_components,
    "SOIL_SENSOR": hass_sensor_components
}

def publish_hass_discovery(device, onlychanges=False):
    components = HASS_COMPONENTS[device.type](device)
    # radio link between the Gardena gateway and the device
    components["connectivity"] = {
        "platform": "binary_sensor",
        "name": "Connectivity",
        "unique_id": f"{device.serial}_connectivity",
        "device_class": "connectivity",
        "entity_category": "diagnostic",
        "value_template": "{{ {'ONLINE': 'ON', 'OFFLINE': 'OFF'}.get(value_json.rf_link_state) }}"
    }
    # some devices don't have a battery
    if device.battery_level != "N/A" and device.battery_state != "NO_BATTERY":
        components["battery"] = {
            "platform": "sensor",
            "name": "Battery",
            "unique_id": f"{device.serial}_battery",
            "device_class": "battery",
            "unit_of_measurement": "%",
            "value_template": "{{ value_json.battery_level if value_json.battery_level != 'N/A' else None }}"
        }
    publish_hass_discovery_device(
        f"gardena2mqtt_{device.serial}",
        f"{mqttprefix}/{device.name}",
        {
            "name": device.name,
            "manufacturer": "Gardena",
            "model": device.model_type,
            "serial_number": str(device.serial),
            "identifiers": [device.serial, device.id],
            "via_device": "gardena2mqtt"
        },
        components,
        onlychanges,
        state_topic="~",
        availability=hass_availability()
    )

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

# subscribe to the control topic of a device if not already done
# (subscribing again would make the broker send retained commands again)
def subscribe_device(device):
    topic = f"{mqttprefix}/{device.name}/control"
    if topic not in subscribedtopics:
        subscribedtopics.add(topic)
        mqttclient.subscribe(topic)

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
        subscribe_device(device)
        if homeassistant:
            # entities change when the device or one of its valves is renamed
            publish_hass_discovery(device, onlychanges=True)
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
    homeassistantwateringduration = int(os.getenv("HOMEASSISTANT_WATERING_DURATION", 30))
    if homeassistantmowingduration <= 0 or homeassistantwateringduration <= 0:
        logging.error('HOMEASSISTANT_MOWING_DURATION and HOMEASSISTANT_WATERING_DURATION must be a positive number of minutes')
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
    discoverypayloads = {}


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
