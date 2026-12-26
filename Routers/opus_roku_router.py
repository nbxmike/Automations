#!/usr/bin/env python3
# Creates a DIYHue lightbulb to control a Roku TV via ECP.
import json
import logging
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import paho.mqtt.client as mqtt
import requests

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import automation_credentials as creds
from automation_surveillance_support import (
    RouterSurveillance,
    publish_observed,
    start_router_surveillance,
    stop_router_surveillance,
)

# --- Configuration ---
DEVICE_TOPIC = "roku_livingroom_hdmi1"
FRIENDLY_NAME = "Living Room HDMI 1"

CMD_TOPIC = f"cmnd/{DEVICE_TOPIC}/POWER"
STAT_TOPIC = f"stat/{DEVICE_TOPIC}/POWER"
TELE_TOPIC = f"tele/{DEVICE_TOPIC}/LWT"
DISCOVERY_TOPIC = f"homeassistant/light/{DEVICE_TOPIC}/light/config"

ROKU_BASE_URL = f"http://{creds.ROKUTV_IP}:8060"
TARGET_INPUT = "tvinput.hdmi1"
POLL_INTERVAL_SECONDS = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

roku_lock = threading.Lock()
last_published_state = None
surveillance = RouterSurveillance("opus_roku_router")


# --- Roku ECP Helper Functions ---
def get_roku_power_mode() -> str:
    """Returns 'PowerOn', 'DisplayOff', 'Ready', or 'Offline'."""
    try:
        resp = requests.get(f"{ROKU_BASE_URL}/query/device-info", timeout=3)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        node = root.find("power-mode")
        return node.text if node is not None else "Unknown"
    except Exception as e:
        logging.debug(f"Roku device-info unreachable: {e}")
        return "Offline"


def get_roku_active_app() -> str:
    """Returns active app/input ID (e.g., 'tvinput.hdmi1', '2595' for Crunchyroll)."""
    try:
        resp = requests.get(f"{ROKU_BASE_URL}/query/active-app", timeout=3)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        app = root.find("app")
        return app.attrib.get("id", "") if app is not None else ""
    except Exception as e:
        logging.debug(f"Roku active-app unreachable: {e}")
        return ""


def is_roku_on_hdmi1() -> bool:
    """Returns True only if the TV is powered on AND actively displaying HDMI 1."""
    return (
        get_roku_power_mode() == "PowerOn"
        and get_roku_active_app() == TARGET_INPUT
    )


def turn_on_hdmi1() -> bool:
    """Powers on the Roku TV (if needed) and switches to HDMI 1."""
    with roku_lock:
        power_mode = get_roku_power_mode()
        if power_mode == "Offline":
            logging.error(f"Roku TV at {creds.ROKUTV_IP} is offline or unreachable.")
            return False

        # 1. Power on only if currently off or in standby
        if power_mode != "PowerOn":
            logging.info("TV is off/standby. Sending PowerOn...")
            requests.post(f"{ROKU_BASE_URL}/keypress/PowerOn", timeout=3)
            for _ in range(12):  # Wait up to 6 seconds for wake
                time.sleep(0.5)
                if get_roku_power_mode() == "PowerOn":
                    break
            else:
                logging.warning("Timed out waiting for Roku to report PowerOn.")

        # 2. Switch to HDMI 1 if not already active (overrides apps or other inputs)
        current_app = get_roku_active_app()
        if current_app != TARGET_INPUT:
            logging.info(
                f"Current app/input is '{current_app}'. Switching to {TARGET_INPUT}..."
            )
            requests.post(f"{ROKU_BASE_URL}/launch/{TARGET_INPUT}", timeout=3)
            time.sleep(1.0)

            # Fallback to discrete keypress if /launch didn't take immediately
            if get_roku_active_app() != TARGET_INPUT:
                logging.info("Retrying switch via discrete InputHDMI1 keypress...")
                requests.post(f"{ROKU_BASE_URL}/keypress/InputHDMI1", timeout=3)
                time.sleep(0.5)
        else:
            logging.info("TV is already ON and set to HDMI 1.")

        return is_roku_on_hdmi1()


def turn_off_tv() -> bool:
    """Turns off the Roku TV if it is currently on."""
    with roku_lock:
        if get_roku_power_mode() == "PowerOn":
            logging.info("Turning Roku TV OFF...")
            requests.post(f"{ROKU_BASE_URL}/keypress/PowerOff", timeout=3)
            time.sleep(1.0)
        else:
            logging.info("Roku TV is already OFF.")
        return False


# --- MQTT Discovery & State Sync Logic ---
def publish_discovery(client: mqtt.Client):
    """Publishes MQTT discovery so HA-compatible bridges such as diyHue find the light."""
    discovery_payload = {
        "name": FRIENDLY_NAME,
        "unique_id": f"virtual_{DEVICE_TOPIC}_01",
        "command_topic": CMD_TOPIC,
        "state_topic": STAT_TOPIC,
        "availability_topic": TELE_TOPIC,
        "payload_on": "ON",
        "payload_off": "OFF",
        "payload_available": "Online",
        "payload_not_available": "Offline",
        "optimistic": False,
        "qos": 1,
        "retain": True,
        "device": {
            "identifiers": [f"{DEVICE_TOPIC}_id"],
            "name": FRIENDLY_NAME,
            "manufacturer": "Custom Python Bridge",
            "model": "Roku ECP HDMI Controller",
        },
    }
    result = publish_observed(
        client, DISCOVERY_TOPIC, json.dumps(discovery_payload), surveillance, retain=True
    )
    if result.rc == 0:
        logging.info(f"Published MQTT discovery config to {DISCOVERY_TOPIC}")


def publish_state(client: mqtt.Client, is_on: bool, force: bool = False):
    global last_published_state
    state_str = "ON" if is_on else "OFF"
    if force or state_str != last_published_state:
        result = publish_observed(
            client, STAT_TOPIC, state_str, surveillance, qos=1, retain=True
        )
        if result.rc == 0:
            last_published_state = state_str
            surveillance.record_success(state="ON" if is_on else "OFF")
            logging.info(f"Published {STAT_TOPIC} -> {state_str}")


def extract_command_state(raw_payload: str):
    """Extract ON/OFF from plain or JSON MQTT command payloads."""
    text = raw_payload.strip()
    if not text:
        return None

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None

    if isinstance(data, dict):
        state = next(
            (value for key, value in data.items() if str(key).upper() == "STATE"),
            None,
        )
    else:
        state = text

    if isinstance(state, bool):
        return "ON" if state else "OFF"
    if isinstance(state, (int, float)) and not isinstance(state, bool):
        if state in (0, 1):
            return "ON" if state == 1 else "OFF"
        return None
    if isinstance(state, str):
        normalized = state.strip().upper()
        if normalized in ("ON", "1", "TRUE", "YES"):
            return "ON"
        if normalized in ("OFF", "0", "FALSE", "NO"):
            return "OFF"
    return None


def on_connect(client, userdata, flags, reason_code, properties=None):
    reason_value = getattr(reason_code, "value", reason_code)
    logging.info(
        f"Connected to MQTT broker at {creds.MQTT_BROKER}:{creds.MQTT_PORT} (rc={reason_code})"
    )
    if reason_value != 0:
        return
    publish_discovery(client)
    publish_observed(client, TELE_TOPIC, "Online", surveillance, qos=1, retain=True)
    if not surveillance.subscribe(client, CMD_TOPIC, qos=1):
        logging.error("Unable to subscribe to Roku command topic %s", CMD_TOPIC)
    publish_state(client, is_roku_on_hdmi1(), force=True)


def on_message(client, userdata, msg):
    # Ignore retained command messages so a broker/service restart never replays an old ON/OFF
    if msg.retain:
        logging.info(
            f"Ignoring retained command on {msg.topic}; clearing retained flag on broker."
        )
        client.publish(CMD_TOPIC, payload=b"", qos=1, retain=True)
        return

    payload = msg.payload.decode("utf-8", errors="ignore").strip()
    logging.info(f"Received {msg.topic}: {payload}")
    command_state = extract_command_state(payload)

    if command_state == "ON":
        surveillance.command_received("power_on")
        active = turn_on_hdmi1()
        publish_state(client, active, force=True)
    elif command_state == "OFF":
        surveillance.command_received("power_off")
        active = turn_off_tv()
        publish_state(client, active, force=True)
    elif not payload:
        publish_state(client, is_roku_on_hdmi1(), force=True)


def poll_roku_state(client: mqtt.Client):
    """Background loop to keep diyHue synced if the physical remote or Roku UI is used."""
    while True:
        time.sleep(POLL_INTERVAL_SECONDS)
        if not roku_lock.locked():
            publish_state(client, is_roku_on_hdmi1())


def main():
    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=f"{DEVICE_TOPIC}_svc"
        )
    else:
        client = mqtt.Client(client_id=f"{DEVICE_TOPIC}_svc")

    if creds.MQTT_USER:
        client.username_pw_set(creds.MQTT_USER, creds.MQTT_PASS)

    client.will_set(TELE_TOPIC, "Offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = lambda *args, **kwargs: None

    poller = threading.Thread(target=poll_roku_state, args=(client,), daemon=True)
    poller.start()

    retry_state = start_router_surveillance(client, surveillance)
    try:
        client.connect_async(creds.MQTT_BROKER, creds.MQTT_PORT, keepalive=60)
        client.loop_forever(retry_first_connection=True)
    finally:
        stop_router_surveillance(surveillance, retry_state)
        client.disconnect()


if __name__ == "__main__":
    main()
