#!/usr/bin/env python3
# Routes christmasTreeGhostly on/off commands to both Christmas tree Zigbee2MQTT lights.
import json
import logging
import socket
import sys
from pathlib import Path
from typing import Dict

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from paho.mqtt import client as mqtt_client

from automation_credentials import MQTT_BROKER, MQTT_PASS, MQTT_PORT, MQTT_USER
from automation_surveillance_support import (
    RouterSurveillance,
    start_router_surveillance,
    stop_router_surveillance,
)

VIRTUAL_NAME = "christmasTreeGhostly"
ZIGBEE2MQTT_SET_TOPICS = (
    "zigbee2mqtt/ikea3_0d1b/set",
    "zigbee2mqtt/ikea4-048f/set",
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")

surveillance = RouterSurveillance("christmasTree_spectre_router")

TOPIC_TO_KIND: Dict[str, str] = {
    f"lights/{VIRTUAL_NAME}/set": "ha_set_json",
    f"cmnd/{VIRTUAL_NAME}/POWER": "power_text",
    f"cmnd/{VIRTUAL_NAME}/SET": "power_text",
}

MQTT_CLIENT_ID_SUFFIX = "a7d4c92f"


def generate_client_id():
    hostname = socket.gethostname()
    return f"{hostname}_ChristmasTreeSpectreRouter_{MQTT_CLIENT_ID_SUFFIX}"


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


def _publish_state(client, source_topic: str, state: bool):
    payload = json.dumps({"state": "ON" if state else "OFF"})
    for destination_topic in ZIGBEE2MQTT_SET_TOPICS:
        surveillance.publish_forward(client, destination_topic, payload)
        logging.info(
            "Forwarding attempt %s -> %s payload=%s",
            source_topic,
            destination_topic,
            payload,
        )


def route_christmas_tree_spectre_command(client, topic: str, payload: str):
    kind = TOPIC_TO_KIND.get(topic)
    if kind is None:
        return
    surveillance.command_received(kind)

    if kind == "ha_set_json":
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            logging.warning("Ignored invalid virtual-light JSON command on %s: %r", topic, payload)
            return
        if not isinstance(data, dict) or "state" not in data:
            logging.warning("Ignored virtual-light JSON command without state on %s: %r", topic, payload)
            return
        raw_state = data["state"]
    else:
        raw_state = payload

    state = _normalize_bool(raw_state)
    if state is None:
        logging.warning("Ignored unsupported power payload on %s: %r", topic, raw_state)
        return
    _publish_state(client, topic, state)


def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode(errors="replace").strip()
        route_christmas_tree_spectre_command(client, msg.topic, payload)
    except Exception:
        logging.exception("Unhandled error in Christmas tree MQTT message handler.")


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker for %s router.", VIRTUAL_NAME)
        for topic in sorted(TOPIC_TO_KIND):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
    else:
        logging.error("Failed to connect to MQTT broker for %s router. rc=%s", VIRTUAL_NAME, rc)


def on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logging.warning("Unexpected MQTT disconnect (rc=%s). Reconnecting...", rc)
    else:
        logging.info("Disconnected from MQTT broker.")


def main():
    client_id = generate_client_id()
    logging.info("Using MQTT client_id: %s", client_id)

    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.on_message = on_message
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    retry_state = start_router_surveillance(client, surveillance)
    try:
        logging.info("Connecting to MQTT broker at %s...", MQTT_BROKER)
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        logging.info("Christmas tree spectre MQTT router running. Press Ctrl+C to exit.")
        client.loop_forever(retry_first_connection=True)
    except KeyboardInterrupt:
        logging.info("Shutting down Christmas tree spectre router...")
    finally:
        stop_router_surveillance(surveillance, retry_state)
        client.disconnect()


if __name__ == "__main__":
    main()
