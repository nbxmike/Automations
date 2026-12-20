# Turns on the kitchen LED strips, Girier dimmer, and first Wyze plug outlet when
# presence is detected between 05:00 local time and sunrise. The lights are set
# to 350 mireds and brightness 200, matching the desired warm early-morning scene.
import asyncio
import json
import logging
import socket
import sys
from datetime import datetime, time
from pathlib import Path
from typing import Dict, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import (
    Surveillance, publish_observed, publish_work, start_surveillance, stop_surveillance,
)
from paho.mqtt import client as mqtt_client

try:
    from astral import Observer
    from astral.sun import sun
except ImportError:
    Observer = None
    sun = None

# --- Configuration ---

PRESENCE_SENSOR_TOPIC = "zigbee2mqtt/Kitchen Presence"
FOYER_STAIR_MOTION_TOPIC = "zigbee2mqtt/FoyerStairMotion"
PRESENCE_SENSOR_TOPICS = (PRESENCE_SENSOR_TOPIC, FOYER_STAIR_MOTION_TOPIC)
STRIP_SET_TOPICS = [
    "zigbee2mqtt/Fridge LED Strip/set",
    "zigbee2mqtt/Sink LED Strip/set",
]
STRIP_STATE_TOPICS = [
    topic[:-4] if topic.endswith("/set") else topic for topic in STRIP_SET_TOPICS
]
STRIP_GET_TOPICS = [f"{topic}/get" for topic in STRIP_STATE_TOPICS]
DIMMER_SET_TOPIC = "girier01/11/set"
DIMMER_STATE_TOPIC = "girier01/11/get"
# Tasmota CCT strip: Dimmer is 0-100 and CT is 153-500 mireds.
TASMOTA_STRIP_NAME = "KitchenCombinedStrip"
TASMOTA_STRIP_BACKLOG_TOPIC = f"cmnd/{TASMOTA_STRIP_NAME}/Backlog0"
TASMOTA_STRIP_STATE_REQUEST_TOPIC = f"cmnd/{TASMOTA_STRIP_NAME}/STATE"
TASMOTA_STRIP_STATE_TOPICS = (
    f"stat/{TASMOTA_STRIP_NAME}/RESULT",
    f"tele/{TASMOTA_STRIP_NAME}/STATE",
)
TASMOTA_STRIP_STATE_KEY = TASMOTA_STRIP_NAME
ZIGBEE_BRIGHTNESS_MAX = 254
TASMOTA_CT_MIN = 153
TASMOTA_CT_MAX = 500
GARDEN_LIGHTS_SET_TOPIC = "zigbee2mqtt/GardenLights/set"
GARDEN_LIGHTS_STATE_TOPIC = "zigbee2mqtt/GardenLights"
GARDEN_PATH_SET_TOPIC = "zigbee2mqtt/gardenPath/set"
GARDEN_PATH_STATE_TOPIC = "zigbee2mqtt/gardenPath"
BACKDOOR_LIGHT_SET_TOPIC = "zigbee2mqtt/BackDoor/set"
BACKDOOR_LIGHT_STATE_TOPIC = "zigbee2mqtt/BackDoor"
POWER1_ON_TOPIC = "cmnd/wyzeParkingTree/POWER1"
POWER1_STATE_TOPIC = "stat/wyzeParkingTree/POWER1"
FRONTYARD_POWER_TOPICS = {
    "cmnd/wyzeFrontYard/POWER1": "stat/wyzeFrontYard/POWER1",
    "cmnd/wyzeFrontYard/POWER2": "stat/wyzeFrontYard/POWER2",
}
FRONTYARD_POWER_STATE_TOPICS = tuple(FRONTYARD_POWER_TOPICS.values())
DEVICE_STATE_TOPICS = (
    STRIP_STATE_TOPICS
    + [
        DIMMER_STATE_TOPIC,
        GARDEN_LIGHTS_STATE_TOPIC,
        GARDEN_PATH_STATE_TOPIC,
        BACKDOOR_LIGHT_STATE_TOPIC,
        POWER1_STATE_TOPIC,
        *FRONTYARD_POWER_STATE_TOPICS,
    ]
)

EARLIEST_TIME = time(5, 0)
MORNING_BRIGHTNESS = 127
MORNING_COLOR_TEMP = 500

# Set your kitchen location for sunrise calculation.
LATITUDE: Optional[float] = 42.61281053611971
LONGITUDE: Optional[float] = -70.68931574583688

# Logging Setup
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
surveillance = Surveillance("kitchen_early_morning_on", "action")
surveillance.details = {"accepted_commands": 0, "sunrise_at": None}

last_motion_state: Dict[str, Optional[bool]] = {topic: None for topic in PRESENCE_SENSOR_TOPICS}
device_state: Dict[str, Optional[bool]] = {topic: None for topic in DEVICE_STATE_TOPICS}
device_state[TASMOTA_STRIP_STATE_KEY] = None
missing_sun_config_logged = False


# Randomly assigned during development; static per implementation for readable,
# consistent logs. Re-randomize at least when using this script as a new-program template.
MQTT_CLIENT_ID_SUFFIX = "01e3644e"


def generate_client_id():
    """Build a descriptive, stable MQTT client ID for this host and script."""
    hostname = socket.gethostname()
    fixed_label = "KitchenEarlyMorningOn"
    return f"{hostname}_{fixed_label}_{MQTT_CLIENT_ID_SUFFIX}"


def _extract_presence(data):
    """Return presence bool when available, otherwise None."""
    presence_value = data.get("presence")
    if presence_value is None:
        presence_value = data.get("occupancy")
    if presence_value is None:
        return None
    return bool(presence_value)


def _extract_power_state(data):
    """Return power bool when available, otherwise None."""
    if isinstance(data, (int, float)):
        return data > 0

    if not isinstance(data, dict):
        return None

    state = data.get("state")
    if isinstance(state, str):
        state_upper = state.upper()
        if state_upper == "ON":
            return True
        if state_upper == "OFF":
            return False

    brightness = data.get("brightness")
    if isinstance(brightness, (int, float)):
        return brightness > 0

    return None


def _extract_tasmota_power_state(data):
    """Return power bool from a Tasmota RESULT/STATE payload, otherwise None."""
    if not isinstance(data, dict):
        return None
    for key in ("POWER", "POWER1"):
        state = data.get(key)
        if isinstance(state, str) and state.upper() in {"ON", "OFF"}:
            return state.upper() == "ON"
    return None


def _zigbee_to_tasmota_dimmer(brightness):
    if brightness <= 0:
        return 0
    return max(1, min(100, round(brightness * 100 / ZIGBEE_BRIGHTNESS_MAX)))


def _is_before_sunrise_after_five_am():
    """Return True when local time is between 05:00 and sunrise."""
    global missing_sun_config_logged

    if Observer is None or sun is None:
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        with surveillance.lock:
            surveillance.details["sunrise_at"] = None
        if not missing_sun_config_logged:
            logging.error("astral is not installed. Install with: apt install python3-astral")
            missing_sun_config_logged = True
        return False

    if LATITUDE is None or LONGITUDE is None:
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        with surveillance.lock:
            surveillance.details["sunrise_at"] = None
        if not missing_sun_config_logged:
            logging.error(
                "Set LATITUDE and LONGITUDE in kitchen_early_morning_on.py for sunrise checks."
            )
            missing_sun_config_logged = True
        return False

    now = datetime.now().astimezone()
    try:
        observer = Observer(latitude=LATITUDE, longitude=LONGITUDE)
        sunrise = sun(observer, date=now.date(), tzinfo=now.tzinfo)["sunrise"]
    except (ValueError, TypeError, KeyError):
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        with surveillance.lock:
            surveillance.details["sunrise_at"] = None
        logging.error("Unable to calculate sunrise.")
        return False
    surveillance.condition("solar", False, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
    with surveillance.lock:
        surveillance.details["sunrise_at"] = int(sunrise.timestamp())

    return now.time() >= EARLIEST_TIME and now < sunrise


def send_early_morning_on_command(client):
    """Turn on devices only when they're OFF or their state is unknown."""
    payload = json.dumps(
        {
            "state": "ON",
            "brightness": MORNING_BRIGHTNESS,
            "color_temp": MORNING_COLOR_TEMP,
        }
    )

    for topic in STRIP_SET_TOPICS:
        state_topic = topic[:-4] if topic.endswith("/set") else topic
        if device_state.get(state_topic) is True:
            logging.info(f"Leaving strip already ON: {state_topic}")
            continue

        publish_work(client, topic, payload, surveillance)
        logging.info(
            f"Attempted early-morning ON command to {topic}: "
            f"Brightness={MORNING_BRIGHTNESS}, ColorTemp={MORNING_COLOR_TEMP}"
        )

    if device_state.get(TASMOTA_STRIP_STATE_KEY) is True:
        logging.info(f"Leaving strip already ON: {TASMOTA_STRIP_NAME}")
    else:
        tasmota_dimmer = _zigbee_to_tasmota_dimmer(MORNING_BRIGHTNESS)
        tasmota_ct = max(TASMOTA_CT_MIN, min(TASMOTA_CT_MAX, MORNING_COLOR_TEMP))
        tasmota_backlog = f"Dimmer {tasmota_dimmer}; CT {tasmota_ct}"
        publish_work(client, TASMOTA_STRIP_BACKLOG_TOPIC, tasmota_backlog, surveillance)
        logging.info(
            f"Attempted early-morning ON command to {TASMOTA_STRIP_BACKLOG_TOPIC}: {tasmota_backlog}"
        )

    if device_state.get(DIMMER_STATE_TOPIC) is not True:
        publish_work(client, DIMMER_SET_TOPIC, str(MORNING_BRIGHTNESS), surveillance)
        logging.info(
            f"Attempted early-morning brightness command to {DIMMER_SET_TOPIC}: "
            f"Brightness={MORNING_BRIGHTNESS}"
        )
    else:
        logging.info(f"Leaving dimmer already ON: {DIMMER_STATE_TOPIC}")

    if device_state.get(GARDEN_LIGHTS_STATE_TOPIC) is not True:
        garden_payload = json.dumps({"state": "ON"})
        publish_work(client, GARDEN_LIGHTS_SET_TOPIC, garden_payload, surveillance, retain=False)
        logging.info(
            f"Attempted early-morning ON command to {GARDEN_LIGHTS_SET_TOPIC}: {garden_payload}"
        )
    else:
        logging.info(f"Leaving GardenLights already ON: {GARDEN_LIGHTS_STATE_TOPIC}")

    if device_state.get(GARDEN_PATH_STATE_TOPIC) is not True:
        garden_path_payload = json.dumps({"state": "ON"})
        publish_work(client, GARDEN_PATH_SET_TOPIC, garden_path_payload, surveillance, retain=False)
        logging.info(
            f"Attempted early-morning ON command to {GARDEN_PATH_SET_TOPIC}: {garden_path_payload}"
        )
    else:
        logging.info(f"Leaving gardenPath already ON: {GARDEN_PATH_STATE_TOPIC}")

    if device_state.get(BACKDOOR_LIGHT_STATE_TOPIC) is not True:
        backdoor_payload = json.dumps({"state": "ON", "brightness": 50})
        publish_work(client, BACKDOOR_LIGHT_SET_TOPIC, backdoor_payload, surveillance, retain=False)
        logging.info(
            f"Attempted early-morning ON command to {BACKDOOR_LIGHT_SET_TOPIC}: {backdoor_payload}"
        )
    else:
        logging.info(f"Leaving BackDoor light already ON: {BACKDOOR_LIGHT_STATE_TOPIC}")

    if device_state.get(POWER1_STATE_TOPIC) is not True:
        publish_work(client, POWER1_ON_TOPIC, "ON", surveillance, retain=False)
        logging.info(f"Attempted early-morning ON command to {POWER1_ON_TOPIC}")
    else:
        logging.info(f"Leaving first Wyze plug outlet already ON: {POWER1_STATE_TOPIC}")

    for topic, state_topic in FRONTYARD_POWER_TOPICS.items():
        if device_state.get(state_topic) is not True:
            publish_work(client, topic, "ON", surveillance, retain=False)
            logging.info(f"Attempted early-morning ON command to {topic}")
        else:
            logging.info(f"Leaving Wyze front-yard outlet already ON: {state_topic}")


def on_message(client, userdata, msg):
    """Handle incoming motion/presence messages and trigger early morning lights."""
    try:
        raw_payload = msg.payload.decode(errors="replace")
        data = json.loads(raw_payload)

        if msg.topic in PRESENCE_SENSOR_TOPICS:
            is_present = _extract_presence(data)
            if is_present is None:
                return

            previous_state = last_motion_state.get(msg.topic)
            if previous_state is not None and is_present == previous_state:
                return

            last_motion_state[msg.topic] = is_present

            if is_present and _is_before_sunrise_after_five_am():
                logging.info(
                    "Morning motion trigger matched from %s. Turning kitchen lights and supported outlets on only when off or unknown.",
                    msg.topic,
                )
                send_early_morning_on_command(client)
            return

        if msg.topic in TASMOTA_STRIP_STATE_TOPICS:
            power_state = _extract_tasmota_power_state(data)
            if power_state is None:
                return

            previous_state = device_state.get(TASMOTA_STRIP_STATE_KEY)
            device_state[TASMOTA_STRIP_STATE_KEY] = power_state

            if previous_state != power_state:
                logging.info(
                    f"Device state changed: {TASMOTA_STRIP_NAME} -> {'ON' if power_state else 'OFF'}"
                )
            return

        if msg.topic in DEVICE_STATE_TOPICS:
            power_state = _extract_power_state(data)
            if power_state is None:
                return

            previous_state = device_state.get(msg.topic)
            device_state[msg.topic] = power_state

            if previous_state != power_state:
                logging.info(
                    f"Device state changed: {msg.topic} -> {'ON' if power_state else 'OFF'}"
                )
            return

    except json.JSONDecodeError:
        if msg.topic in DEVICE_STATE_TOPICS or msg.topic in TASMOTA_STRIP_STATE_TOPICS:
            logging.debug(f"Non-JSON state payload ignored for {msg.topic}: {raw_payload}")
        else:
            logging.error("Failed to parse JSON payload from MQTT message.")
    except Exception:
        logging.exception("Unhandled error in MQTT message handler.")


def _request_light_states(client):
    """Request current state from the devices that support a GET topic."""
    for topic in STRIP_GET_TOPICS:
        publish_observed(client, topic, json.dumps({"state": ""}), surveillance)
        logging.info(f"Attempted state request to {topic}")

    publish_observed(client, DIMMER_STATE_TOPIC, json.dumps({"state": ""}), surveillance)
    logging.info(f"Attempted state request to {DIMMER_STATE_TOPIC}")

    publish_observed(client, TASMOTA_STRIP_STATE_REQUEST_TOPIC, "", surveillance)
    logging.info(f"Attempted state request to {TASMOTA_STRIP_STATE_REQUEST_TOPIC}")


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker.")
        for topic in PRESENCE_SENSOR_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)

        for topic in DEVICE_STATE_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)

        for topic in TASMOTA_STRIP_STATE_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)

        _request_light_states(client)
    else:
        logging.error(f"Failed to connect to MQTT broker. rc={rc}")


def on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logging.warning(f"Unexpected MQTT disconnect (rc={rc}). Reconnecting...")
    else:
        logging.info("Disconnected from MQTT broker.")


async def main():
    client_id = generate_client_id()
    logging.info(f"Using MQTT client_id: {client_id}")

    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )

    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    client.on_message = on_message
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    surveillance_task = start_surveillance(client, surveillance)
    try:
        logging.info(f"Connecting to MQTT broker at {MQTT_BROKER}...")
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        client.loop_start()
        logging.info("Early morning automation script running. Press Ctrl+C to exit.")
        while True:
            await asyncio.sleep(1)
    except KeyboardInterrupt:
        logging.info("Shutting down...")
    finally:
        await stop_surveillance(surveillance, surveillance_task)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
