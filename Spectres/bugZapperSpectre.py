#!/usr/bin/env python3
# Emulates a Home Assistant on/off light.
import json
import logging
import signal
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PASS, MQTT_PORT, MQTT_USER
from automation_surveillance_support import SpectreSurveillance
from automation_surveillance_support import publish_observed, start_sync_surveillance, stop_sync_surveillance
from paho.mqtt import client as mqtt_client

DEVICE_NAME = "bugZapperGhostly"
HA_COMMAND_TOPIC = f"lights/{DEVICE_NAME}/set"
HA_STATE_TOPIC = f"lights/{DEVICE_NAME}/state"
HA_DISCOVERY_TOPIC = f"homeassistant/light/{DEVICE_NAME}/light/config"
POWER_TOPIC = f"cmnd/{DEVICE_NAME}/POWER"
SET_TOPIC = f"cmnd/{DEVICE_NAME}/SET"

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")

device_state = False

COMMAND_KINDS = {
    POWER_TOPIC: "power_text",
    SET_TOPIC: "power_text",
    HA_COMMAND_TOPIC: "ha_set_json",
}


class Surveillance(SpectreSurveillance):
    def __init__(self, clock=None, wall_clock=None):
        super().__init__(
            Path(__file__).stem,
            lambda: {"state": "ON" if device_state else "OFF"},
            clock, wall_clock,
        )


surveillance = Surveillance()


def _publish_observed(client, topic, payload, **kwargs):
    return publish_observed(client, topic, payload, surveillance, **kwargs)


def _normalize_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().upper()
        if text in {"ON", "TRUE", "1", "YES"}:
            return True
        if text in {"OFF", "FALSE", "0", "NO"}:
            return False
    return None


def _publish_state(client):
    with surveillance.lock:
        state_value = "ON" if device_state else "OFF"
        surveillance.update_state()
        results = [_publish_observed(client, f"stat/{DEVICE_NAME}/POWER", state_value, retain=True)]
        payload = {
            "device": DEVICE_NAME,
            "state": state_value,
            "time_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        results.append(_publish_observed(client, f"stat/{DEVICE_NAME}/STATE", json.dumps(payload), retain=True))
        results.append(_publish_observed(client, HA_STATE_TOPIC, json.dumps({"state": state_value}), retain=True))
        if all(result.rc == 0 for result in results):
            surveillance.state_published()
            logging.info("Published %s state=%s", DEVICE_NAME, state_value)
        else:
            logging.error("Unable to publish all %s state messages", DEVICE_NAME)


def _publish_discovery(client):
    discovery_payload = {
        "name": DEVICE_NAME,
        "unique_id": f"virtual_{DEVICE_NAME}_01",
        "command_topic": HA_COMMAND_TOPIC,
        "state_topic": HA_STATE_TOPIC,
        "device": {
            "identifiers": [f"{DEVICE_NAME}_id"],
            "name": DEVICE_NAME,
            "model": "LTW001",
            "manufacturer": "Custom",
        },
    }
    result = surveillance.publish_discovery(client, HA_DISCOVERY_TOPIC, json.dumps(discovery_payload))
    if result.rc == 0:
        logging.info("Published discovery for %s to %s", DEVICE_NAME, HA_DISCOVERY_TOPIC)


def _set_state(client, new_state):
    global device_state
    with surveillance.lock:
        device_state = bool(new_state)
        _publish_state(client)


def _handle_json_command(client, payload):
    global device_state
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        logging.warning("Ignored invalid %s JSON command: %r", DEVICE_NAME, payload)
        return

    if not isinstance(data, dict):
        logging.warning("Ignored non-object %s JSON command: %r", DEVICE_NAME, payload)
        return

    if "state" not in data:
        return
    state_value = _normalize_bool(data["state"])
    if state_value is None:
        logging.warning("Ignored invalid %s state in JSON command: %r", DEVICE_NAME, data["state"])
        return
    _set_state(client, state_value)


def _handle_message(client, userdata, msg):
    try:
        payload = msg.payload.decode(errors="replace").strip()
        if msg.topic in {POWER_TOPIC, SET_TOPIC}:
            value = _normalize_bool(payload)
            if value is None:
                logging.warning("Ignored unsupported command on %s: %r", msg.topic, payload)
                return
            _set_state(client, value)
            return
        if msg.topic == HA_COMMAND_TOPIC:
            _handle_json_command(client, payload)
            return
    except Exception:
        logging.exception("Unhandled error in MQTT message handler for %s.", DEVICE_NAME)


def on_message(client, userdata, msg):
    kind = COMMAND_KINDS.get(msg.topic)
    if kind is None:
        return
    with surveillance.lock:
        surveillance.command_received(kind)
        try:
            _handle_message(client, userdata, msg)
        finally:
            surveillance.update_state()


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker for %s.", DEVICE_NAME)
        for topic in [POWER_TOPIC, SET_TOPIC, HA_COMMAND_TOPIC]:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        _publish_discovery(client)
        _set_state(client, False)
    else:
        logging.error("Failed to connect to MQTT broker for %s. rc=%s", DEVICE_NAME, rc)


def on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logging.warning("Unexpected MQTT disconnect for %s (rc=%s). Reconnecting...", DEVICE_NAME, rc)
    else:
        logging.info("Disconnected from MQTT broker for %s.", DEVICE_NAME)


def handle_shutdown(signum, frame):
    logging.info("Shutdown signal received for %s. Exiting.", DEVICE_NAME)
    raise SystemExit(0)


def main():
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    hostname = socket.gethostname()
    client_id = f"{hostname}_{DEVICE_NAME}"
    logging.info("Using MQTT client_id: %s", client_id)

    client = mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION2, client_id=client_id)
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.on_message = on_message
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    retry_state = start_sync_surveillance(client, surveillance)
    try:
        logging.info("Connecting to MQTT broker at %s...", MQTT_BROKER)
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        logging.info("Virtual device service running for %s.", DEVICE_NAME)
        client.loop_forever(retry_first_connection=True)
    except SystemExit:
        pass
    except KeyboardInterrupt:
        logging.info("Shutting down %s...", DEVICE_NAME)
    finally:
        stop_sync_surveillance(surveillance, retry_state)
        client.disconnect()


if __name__ == "__main__":
    main()
