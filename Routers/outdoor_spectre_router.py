#!/usr/bin/env python3
# Forwards outdoorGhostly commands to the yard virtual devices, not hardware.
import logging
import socket
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import RouterSurveillance, start_router_surveillance, stop_router_surveillance
from paho.mqtt import client as mqtt_client

OUTDOOR_VIRTUAL_NAME = "outdoorGhostly"
YARD_VIRTUAL_NAMES = ("backyardGhostly", "frontyardGhostly")
COMMAND_NAMES = (
    "POWER",
    "SET",
    "brightness",
    "brightnessWithOnOff",
    "colorTemp",
    "colorTempWithOnOff",
)
TOPIC_TO_DESTINATIONS = {
    f"cmnd/{OUTDOOR_VIRTUAL_NAME}/{command}": tuple(
        f"cmnd/{yard}/{command}" for yard in YARD_VIRTUAL_NAMES
    )
    for command in COMMAND_NAMES
}
TOPIC_TO_DESTINATIONS[f"lights/{OUTDOOR_VIRTUAL_NAME}/set"] = tuple(
    f"lights/{yard}/set" for yard in YARD_VIRTUAL_NAMES
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")

surveillance = RouterSurveillance("outdoor_spectre_router")

COMMAND_KINDS = {
    "POWER": "power_text",
    "SET": "power_text",
    "brightness": "brightness",
    "brightnessWithOnOff": "brightness_on",
    "colorTemp": "color_temp",
    "colorTempWithOnOff": "color_temp_on",
}

# Static per implementation for readable, consistent logs.
MQTT_CLIENT_ID_SUFFIX = "c03a71e8"


def generate_client_id():
    hostname = socket.gethostname()
    return f"{hostname}_OutdoorSpectreRouter_{MQTT_CLIENT_ID_SUFFIX}"


def route_outdoor_spectre_command(client, topic: str, payload: bytes):
    """Preserve the command format and leave conversions to the yard routers."""
    destinations = TOPIC_TO_DESTINATIONS.get(topic)
    if destinations is None:
        return
    kind = "ha_set_json" if topic.startswith("lights/") else COMMAND_KINDS[topic.rsplit("/", 1)[-1]]
    surveillance.command_received(kind)
    for destination in destinations:
        result = surveillance.publish_forward(client, destination, payload, retain=False)
        if result.rc != mqtt_client.MQTT_ERR_SUCCESS:
            logging.error(
                "Failed to forward %s -> %s (rc=%s)",
                topic, destination, result.rc,
            )
        else:
            logging.info(
                "Forwarded %s -> %s payload=%r", topic, destination, payload
            )


def on_message(client, userdata, msg):
    try:
        route_outdoor_spectre_command(client, msg.topic, msg.payload)
    except Exception:
        logging.exception("Unhandled error in outdoor MQTT message handler.")


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker for outdoorGhostly router.")
        for topic in sorted(TOPIC_TO_DESTINATIONS):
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
    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2, client_id=client_id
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
        logging.info("Outdoor spectre MQTT router running. Press Ctrl+C to exit.")
        client.loop_forever(retry_first_connection=True)
    except KeyboardInterrupt:
        logging.info("Shutting down outdoor spectre router...")
    finally:
        stop_router_surveillance(surveillance, retry_state)
        client.disconnect()


if __name__ == "__main__":
    main()
