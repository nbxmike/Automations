# Turns on both outlets of a Tasmota-powered Wyze Plug Outdoor at sunset.
# This follows the same MQTT broker setup, geolocation logic, and logging style
# used in kitchen_morning.py.
# File renamed from wyzeParkingTree_sunset.py to yard_sunset_automation.py
# to better describe the yard automation while preserving the original MQTT topics
# and outlet behavior.
import asyncio
import json
import logging
import math
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode
from urllib.request import urlopen

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import Surveillance, publish_work, start_surveillance, stop_surveillance
from paho.mqtt import client as mqtt_client

try:
    from astral import Observer
    from astral.sun import sun
except ImportError:
    Observer = None
    sun = None

# --- Configuration ---

# Set your location for sunset calculation.
# Example: LATITUDE = 51.4778, LONGITUDE = 0.0
LATITUDE: Optional[float] = 42.61281053611971
LONGITUDE: Optional[float] = -70.68931574583688

TEMPERATURE_THRESHOLD_F = 60.0
BACKDOOR_COOL_BRIGHTNESS = 127
BACKDOOR_WARM_BRIGHTNESS = 64
WEATHER_TIMEOUT_SECONDS = 10
WEATHER_MAX_AGE_SECONDS = 3600

# Tasmota dual-outlet Wyze Plug Outdoor command/state topics.
# MQTT Full Topic in the device info screen is "cmnd/wyzeParkingTree/",
# and the state topics are reported under "stat/wyzeParkingTree/".
POWER_COMMAND_TOPICS = [
    "cmnd/wyzeParkingTree/POWER1",
    "cmnd/wyzeParkingTree/POWER2",
    "cmnd/wyzeFrontYard/POWER1",
    "cmnd/wyzeFrontYard/POWER2",
]
GARDEN_LIGHTS_SET_TOPIC = "zigbee2mqtt/GardenLights/set"
GARDEN_PATH_SET_TOPIC = "zigbee2mqtt/gardenPath/set"
BACKDOOR_LIGHT_SET_TOPIC = "zigbee2mqtt/BackDoor/set"
POWER_STATE_TOPICS = [
    "stat/wyzeParkingTree/POWER1",
    "stat/wyzeParkingTree/POWER2",
]

# Logging setup matches the kitchen script style.
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
surveillance = Surveillance("yard_sunset_automation", "action")
surveillance.details = {"accepted_commands": 0, "sunset_at": None, "sunset_triggered": False}

last_power_state = {topic: None for topic in POWER_STATE_TOPICS}
sunset_triggered = False
missing_sun_config_logged = False


# Randomly assigned during development; static per implementation for readable,
# consistent logs. Re-randomize at least when using this script as a new-program template.
MQTT_CLIENT_ID_SUFFIX = "2b114b78"


def generate_client_id():
    """Build a descriptive, stable MQTT client ID for this host and script."""
    hostname = socket.gethostname()
    fixed_label = "YardSunsetAutomation"
    return f"{hostname}_{fixed_label}_{MQTT_CLIENT_ID_SUFFIX}"


def _get_sunset_time():
    """Return today's sunset time in local timezone, or None when config is missing."""
    global missing_sun_config_logged

    if Observer is None or sun is None:
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        if not missing_sun_config_logged:
            logging.error("astral is not installed. Install with: pip install astral")
            missing_sun_config_logged = True
        return None

    if LATITUDE is None or LONGITUDE is None:
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        if not missing_sun_config_logged:
            logging.error(
                "Set LATITUDE and LONGITUDE in yard_sunset_automation.py for sunset checks."
            )
            missing_sun_config_logged = True
        return None

    now = datetime.now().astimezone()
    try:
        observer = Observer(latitude=LATITUDE, longitude=LONGITUDE)
        sunset = sun(observer, date=now.date(), tzinfo=now.tzinfo)["sunset"]
    except (ValueError, TypeError, KeyError):
        surveillance.condition("solar", True, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
        logging.error("Unable to calculate sunset.")
        return None
    surveillance.condition("solar", False, "SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED", "Solar configuration")
    return sunset


def _get_outdoor_temperature_f():
    """Return approximate current air temperature from Open-Meteo, or None."""
    if LATITUDE is None or LONGITUDE is None:
        surveillance.condition("weather", True, "WEATHER_UNAVAILABLE", "WEATHER_RECOVERED", "Weather data")
        logging.warning("No weather coordinates configured; using BackDoor 25%% brightness.")
        return None
    query = urlencode({
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": "temperature_2m",
        "temperature_unit": "fahrenheit",
        "timeformat": "unixtime",
    })
    try:
        with urlopen(
            "https://api.open-meteo.com/v1/forecast?" + query,
            timeout=WEATHER_TIMEOUT_SECONDS,
        ) as response:
            data = json.load(response)
        temperature = data["current"]["temperature_2m"]
        measured_at = data["current"]["time"]
        if data["current_units"]["temperature_2m"] != "\u00b0F":
            raise ValueError("weather response is not in Fahrenheit")
        for value in (temperature, measured_at):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("invalid weather temperature or timestamp")
        age = time.time() - measured_at
        if age < -300 or age > WEATHER_MAX_AGE_SECONDS:
            raise ValueError("weather reading is stale or in the future")
        logging.info("Open-Meteo outdoor temperature: %.1f F", temperature)
        surveillance.condition("weather", False, "WEATHER_UNAVAILABLE", "WEATHER_RECOVERED", "Weather data")
        return temperature
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        surveillance.condition("weather", True, "WEATHER_UNAVAILABLE", "WEATHER_RECOVERED", "Weather data")
        logging.warning("Outdoor temperature unavailable (%s); using BackDoor 25%% brightness.", exc)
        return None


def send_sunset_on_command(client):
    """Send ON commands to both parking and front-yard Wyze relays and selected Zigbee lights."""
    for topic in POWER_COMMAND_TOPICS:
        publish_work(client, topic, "ON", surveillance, retain=False)
        logging.info(f"Attempted sunset ON command to {topic}")

    garden_payload = json.dumps({"state": "ON"})
    publish_work(client, GARDEN_LIGHTS_SET_TOPIC, garden_payload, surveillance, retain=False)
    logging.info(f"Attempted sunset ON command to {GARDEN_LIGHTS_SET_TOPIC}: {garden_payload}")
    publish_work(client, GARDEN_PATH_SET_TOPIC, garden_payload, surveillance, retain=False)
    logging.info(f"Attempted sunset ON command to {GARDEN_PATH_SET_TOPIC}: {garden_payload}")

    temperature = _get_outdoor_temperature_f()
    brightness = (
        BACKDOOR_COOL_BRIGHTNESS
        if temperature is not None and temperature <= TEMPERATURE_THRESHOLD_F
        else BACKDOOR_WARM_BRIGHTNESS
    )
    logging.info("BackDoor sunset brightness: %s%%", 50 if brightness == BACKDOOR_COOL_BRIGHTNESS else 25)
    backdoor_payload = json.dumps({"state": "ON", "brightness": brightness})
    publish_work(client, BACKDOOR_LIGHT_SET_TOPIC, backdoor_payload, surveillance, retain=False)
    logging.info(f"Attempted sunset ON command to {BACKDOOR_LIGHT_SET_TOPIC}: {backdoor_payload}")


def on_message(client, userdata, msg):
    """Log state changes reported by the Tasmota plug."""
    payload = msg.payload.decode(errors="replace").strip()

    if msg.topic in POWER_STATE_TOPICS:
        state = payload.upper()
        if state not in {"ON", "OFF"}:
            return

        previous_state = last_power_state.get(msg.topic)
        last_power_state[msg.topic] = state

        if previous_state != state:
            logging.info(f"Outlet state changed: {msg.topic} -> {state}")


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logging.info("Connected to MQTT broker.")
        for topic in POWER_STATE_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
    else:
        logging.error(f"Failed to connect to MQTT broker. rc={rc}")


def on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logging.warning(f"Unexpected MQTT disconnect (rc={rc}). Reconnecting...")
    else:
        logging.info("Disconnected from MQTT broker.")


async def main():
    global sunset_triggered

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
        logging.info("Yard sunset automation script running. Press Ctrl+C to exit.")
        while True:
            now = datetime.now().astimezone()
            sunset = _get_sunset_time()

            if sunset is not None:
                if now >= sunset and not sunset_triggered:
                    logging.info("Sunset reached. Turning on both outlets.")
                    await asyncio.to_thread(send_sunset_on_command, client)
                    sunset_triggered = True
                elif now < sunset and sunset_triggered:
                    sunset_triggered = False

            with surveillance.lock:
                surveillance.details.update(
                    sunset_at=int(sunset.timestamp()) if sunset is not None else None,
                    sunset_triggered=sunset_triggered,
                )
            await asyncio.sleep(30)
    except KeyboardInterrupt:
        logging.info("Shutting down...")
    finally:
        await stop_surveillance(surveillance, surveillance_task)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
