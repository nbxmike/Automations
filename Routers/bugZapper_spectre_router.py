#!/usr/bin/env python3
# Routes bugZapperGhostly on/off commands to outlet 2 (POWER2) of the
# wyzeParkingTree Tasmota Wyze Plug Outdoor.
import json
import logging
import socket
import sys
from pathlib import Path
from typing import Dict

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import RouterSurveillance, start_router_surveillance, stop_router_surveillance
from paho.mqtt import client as mqtt_client

# --- Configuration ---
BUG_ZAPPER_VIRTUAL_NAMES = ("bugZapperGhostly",)
POWER2_COMMAND_TOPIC = "cmnd/wyzeParkingTree/POWER2"

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")

surveillance = RouterSurveillance("bugZapper_spectre_router")

TOPIC_TO_KIND: Dict[str, str] = {}
for virtual_name in BUG_ZAPPER_VIRTUAL_NAMES:
    TOPIC_TO_KIND[f"lights/{virtual_name}/set"] = "ha_set_json"
    TOPIC_TO_KIND[f"cmnd/{virtual_name}/POWER"] = "power_text"
    TOPIC_TO_KIND[f"cmnd/{virtual_name}/SET"] = "power_text"

# Randomly assigned during development; static per implementation for readable,
# consistent logs. Re-randomize at least when using this script as a new-program template.
MQTT_CLIENT_ID_SUFFIX = "5fd822ad"


def generate_client_id():
    """Build a descriptive, stable MQTT client ID for this host and script."""
    hostname = socket.gethostname()
    fixed_label = "BugZapperSpectreRouter"
    return f"{hostname}_{fixed_label}_{MQTT_CLIENT_ID_SUFFIX}"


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


def _publish_power(client, source_topic: str, state: bool):
    payload = "ON" if state else "OFF"
    surveillance.publish_forward(client, POWER2_COMMAND_TOPIC, payload)
    logging.info("Forwarding attempt %s -> %s payload=%s", source_topic, POWER2_COMMAND_TOPIC, payload)


def route_bug_zapper_spectre_command(client, topic: str, payload: str):
    """Route a bugZapperGhostly command to wyzeParkingTree POWER2."""
    kind = TOPIC_TO_KIND.get(topic)
    if kind is None:
        return
    surveillance.command_received(kind)

    if kind == "ha_set_json":
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            logging.warning("Ignored invalid virtual-device JSON command on %s: %r", topic, payload)
            return
        if not isinstance(data, dict) or "state" not in data:
            logging.warning("Ignored virtual-device JSON command without state on %s: %r", topic, payload)
            return
        raw_state = data["state"]
    else:
        raw_state = payload

    state = _normalize_bool(raw_state)
    if state is None:
        logging.warning("Ignored unsupported power payload on %s: %r", topic, raw_state)
        return
    _publish_power(client, topic, state)


def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode(errors="replace").strip()
        route_bug_zapper_spectre_command(client, msg.topic, payload)
    except Exception:
        logging.exception("Unhandled error in MQTT message handler.")


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker for bugZapperGhostly router.")
        for topic in sorted(TOPIC_TO_KIND):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
    else:
        logging.error("Failed to connect to MQTT broker. rc=%s", rc)


def on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logging.warning("Unexpected MQTT disconnect (rc=%s). Reconnecting...", rc)
    else:
        logging.info("Disconnected from MQTT broker.")


def main():
    client_id = generate_client_id()
    logging.info("Using MQTT client_id: %s", client_id)

    client = mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION2, client_id=client_id)
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.on_message = on_message
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    retry_state = start_router_surveillance(client, surveillance)
    try:
        logging.info("Connecting to MQTT broker at %s...", MQTT_BROKER)
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        logging.info("Bug zapper spectre MQTT router running. Press Ctrl+C to exit.")
        client.loop_forever(retry_first_connection=True)
    except KeyboardInterrupt:
        logging.info("Shutting down bug zapper spectre router...")
    finally:
        stop_router_surveillance(surveillance, retry_state)
        client.disconnect()


if __name__ == "__main__":
    main()
