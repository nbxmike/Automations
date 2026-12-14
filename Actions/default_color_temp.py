#!/usr/bin/env python3
# Applies default kitchen brightness/color temperature after manual ON events
# when those values were not explicitly provided by MQTT commands.
import asyncio
import json
import logging
import socket
from concurrent.futures import CancelledError as FutureCancelledError
from datetime import datetime
import sys
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import Surveillance as SurveillanceBase
from automation_surveillance_support import publish_observed
from paho.mqtt import client as mqtt_client

try:
    from astral import Observer
    from astral.sun import sun
except ImportError:
    Observer = None
    sun = None


# --- Configuration ---

# Kitchen devices controlled by this script (same devices as kitchen_dimming.py).
STRIP_TOPICS = [
    "zigbee2mqtt/Fridge LED Strip/set",
    "zigbee2mqtt/Sink LED Strip/set",
]
DIMMER_SET_TOPIC = "girier01/11/set"
# Tasmota CCT strip: Dimmer is 0-100 and CT is 153-500 mireds.
TASMOTA_STRIP_BACKLOG_TOPIC = "cmnd/KitchenCombinedStrip/Backlog0"
ZIGBEE_BRIGHTNESS_MAX = 254
TASMOTA_CT_MIN = 153
TASMOTA_CT_MAX = 500

# Virtual kitchen-device observation topics.
KITCHEN_VIRTUAL_DEVICE_NAMES = (
    "kitchenGhostly",
)
KITCHEN_POWER_STATE_TOPICS = {
    f"stat/{device_name}/POWER" for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}
MANUAL_POWER_TRIGGER_STATE_TOPICS = {
    f"stat/{device_name}/manuallyTriggeredPower"
    for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}
MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS = {
    f"stat/{device_name}/manuallyTriggeredBrightness"
    for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}
MANUAL_COLOR_TEMP_TRIGGER_STATE_TOPICS = {
    f"stat/{device_name}/manuallyTriggeredColorTemp"
    for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}

# Defaults applied after a manual ON event when no explicit value was sent.
POST_ON_DELAY_SECONDS = 5
DEFAULT_BRIGHTNESS = 200
DAYLIGHT_COLOR_TEMP = 300
NIGHT_COLOR_TEMP = 500

# Set your kitchen location for sunrise/sunset calculation.
LATITUDE: Optional[float] = 42.61281053611971
LONGITUDE: Optional[float] = -70.68931574583688

TRANSITION_SECONDS = 3

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")


class Surveillance(SurveillanceBase):
    def __init__(self, clock=None, wall_clock=None):
        super().__init__("default_color_temp", "action", clock, wall_clock)
        self.details = {
            "successful_default_cycles": 0,
            "last_brightness": None,
            "last_color_temp": None,
        }
        self.solar_config_missing = False

    def completed_cycle(self, brightness, color_temp):
        with self.lock:
            self.last_success_at = int(self.wall_clock())
            self.details["successful_default_cycles"] += 1
            self.details["last_brightness"] = brightness
            self.details["last_color_temp"] = color_temp

    def solar_available(self, available):
        with self.lock:
            if not available and not self.solar_config_missing:
                self.solar_config_missing = True
                self._event("SOLAR_CONFIG_UNAVAILABLE", "automation", "Solar configuration unavailable")
            elif available and self.solar_config_missing:
                self.solar_config_missing = False
                self._event("SOLAR_CONFIG_RECOVERED", "automation", "Solar configuration restored")


surveillance = Surveillance()


def _publish_observed(client, topic, payload):
    return publish_observed(client, topic, payload, surveillance)


last_kitchen_power_state: Optional[bool] = None
manual_brightness_seen = False
manual_color_temp_seen = False
pending_default_task = None
missing_sun_config_logged = False


# Randomly assigned during development; static per implementation for readable,
# consistent logs. Re-randomize at least when using this script as a new-program template.
MQTT_CLIENT_ID_SUFFIX = "9f5f42b1"


def generate_client_id():
    """Build a descriptive, stable MQTT client ID for this host and script."""
    hostname = socket.gethostname()
    fixed_label = "KitchenDefaults"
    return f"{hostname}_{fixed_label}_{MQTT_CLIENT_ID_SUFFIX}"


def _normalize_bool(value):
    text = value.strip().upper()
    if text in {"ON", "TRUE", "1", "YES"}:
        return True
    if text in {"OFF", "FALSE", "0", "NO"}:
        return False
    return None


def _tasmota_light_command(command, transition_seconds):
    """Prefix a light command with one-shot fade settings (Speed is 0.5s steps)."""
    speed = max(1, min(40, round(transition_seconds * 2)))
    return f"Fade2 1; Speed2 {speed}; {command}"


def _zigbee_to_tasmota_dimmer(brightness):
    if brightness <= 0:
        return 0
    return max(1, min(100, round(brightness * 100 / ZIGBEE_BRIGHTNESS_MAX)))


def _is_nighttime():
    """Return True between sunset and sunrise in local time."""
    global missing_sun_config_logged

    if Observer is None or sun is None or LATITUDE is None or LONGITUDE is None:
        surveillance.solar_available(False)
        if not missing_sun_config_logged:
            logging.error(
                "Astral and kitchen coordinates are required for daylight defaults. "
                "Falling back to nighttime color temperature."
            )
            missing_sun_config_logged = True
        return True

    now = datetime.now().astimezone()
    observer = Observer(latitude=LATITUDE, longitude=LONGITUDE)
    solar_events = sun(observer, date=now.date(), tzinfo=now.tzinfo)
    surveillance.solar_available(True)
    return now >= solar_events["sunset"] or now < solar_events["sunrise"]


def _cancel_pending_default_task(reason):
    global pending_default_task
    if pending_default_task is not None and not pending_default_task.done():
        pending_default_task.cancel()
        logging.info("Cancelled pending default apply timer: %s", reason)


async def _apply_defaults_after_delay(client):
    try:
        await asyncio.sleep(POST_ON_DELAY_SECONDS)
        if last_kitchen_power_state is not True:
            logging.info("Virtual kitchen device is no longer ON; skipping default apply.")
            return

        success = True
        applied_brightness = None
        applied_color_temp = None
        if not manual_brightness_seen:
            payload = json.dumps(
                {
                    "brightness": DEFAULT_BRIGHTNESS,
                    "transition": TRANSITION_SECONDS,
                }
            )
            for topic in STRIP_TOPICS:
                success = _publish_observed(client, topic, payload).rc == 0 and success
            result = _publish_observed(
                client,
                TASMOTA_STRIP_BACKLOG_TOPIC,
                _tasmota_light_command(
                    f"Dimmer {_zigbee_to_tasmota_dimmer(DEFAULT_BRIGHTNESS)}",
                    TRANSITION_SECONDS,
                ),
            )
            success = result.rc == 0 and success
            success = _publish_observed(client, DIMMER_SET_TOPIC, payload).rc == 0 and success
            applied_brightness = DEFAULT_BRIGHTNESS
            logging.info("Attempted default brightness=%s after manual ON.", DEFAULT_BRIGHTNESS)
        else:
            logging.info("Skipped default brightness: manual brightness command detected.")

        if not manual_color_temp_seen:
            target_color_temp = NIGHT_COLOR_TEMP if _is_nighttime() else DAYLIGHT_COLOR_TEMP
            color_payload = json.dumps(
                {
                    "color_temp": target_color_temp,
                    "transition": TRANSITION_SECONDS,
                }
            )
            for topic in STRIP_TOPICS:
                success = _publish_observed(client, topic, color_payload).rc == 0 and success
            tasmota_ct = max(TASMOTA_CT_MIN, min(TASMOTA_CT_MAX, target_color_temp))
            result = _publish_observed(
                client,
                TASMOTA_STRIP_BACKLOG_TOPIC,
                _tasmota_light_command(f"CT {tasmota_ct}", TRANSITION_SECONDS),
            )
            success = result.rc == 0 and success
            applied_color_temp = target_color_temp
            logging.info("Attempted default color_temp=%s after manual ON.", target_color_temp)
        else:
            logging.info("Skipped default color temp: manual color-temp command detected.")
        if success:
            surveillance.completed_cycle(applied_brightness, applied_color_temp)
    except asyncio.CancelledError:
        logging.info("Default apply timer cancelled before completion.")


def _log_task_result(future):
    try:
        future.result()
    except FutureCancelledError:
        logging.info("Default apply task cancelled.")
    except Exception:
        surveillance.task_result(False)
        logging.error("Default apply task failed unexpectedly.")
    else:
        surveillance.task_result(True)


def _start_default_apply_timer(client, loop):
    global pending_default_task, manual_brightness_seen, manual_color_temp_seen
    manual_brightness_seen = False
    manual_color_temp_seen = False
    _cancel_pending_default_task("starting new manual ON window")
    pending_default_task = asyncio.run_coroutine_threadsafe(
        _apply_defaults_after_delay(client), loop
    )
    pending_default_task.add_done_callback(_log_task_result)
    logging.info(
        "Detected manual virtual-kitchen ON. Waiting %ss before applying defaults.",
        POST_ON_DELAY_SECONDS,
    )


def on_message(client, userdata, msg, loop):
    global last_kitchen_power_state, manual_brightness_seen, manual_color_temp_seen
    if msg.topic in (surveillance.REQUEST_TOPIC, surveillance.ACK_TOPIC):
        surveillance.message(client, msg)
        return
    payload = msg.payload.decode(errors="replace").strip()
    topic = msg.topic

    if topic in KITCHEN_POWER_STATE_TOPICS:
        parsed = _normalize_bool(payload)
        if parsed is None:
            logging.warning("Ignored unsupported virtual-kitchen POWER state: %r", payload)
            return
        last_kitchen_power_state = parsed
        logging.info("Observed virtual-kitchen POWER=%s from %s", "ON" if parsed else "OFF", topic)
        if not parsed:
            _cancel_pending_default_task(f"{topic} turned OFF")
        return

    if topic in MANUAL_POWER_TRIGGER_STATE_TOPICS:
        parsed = _normalize_bool(payload)
        if parsed is True:
            if last_kitchen_power_state is True:
                _start_default_apply_timer(client, loop)
            else:
                logging.info(
                    "Manual power trigger observed while virtual-kitchen device not ON; skipping."
                )
        return

    if topic in MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS:
        parsed = _normalize_bool(payload)
        if parsed is True:
            manual_brightness_seen = True
            logging.info("Manual brightness command detected during ON window.")
        return

    if topic in MANUAL_COLOR_TEMP_TRIGGER_STATE_TOPICS:
        parsed = _normalize_bool(payload)
        if parsed is True:
            manual_color_temp_seen = True
            logging.info("Manual color-temp command detected during ON window.")
        return


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        surveillance.connection_succeeded()
        logging.info("MQTT connected.")
        for topic in sorted(KITCHEN_POWER_STATE_TOPICS):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        for topic in sorted(MANUAL_POWER_TRIGGER_STATE_TOPICS):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        for topic in sorted(MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        for topic in sorted(MANUAL_COLOR_TEMP_TRIGGER_STATE_TOPICS):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        surveillance.subscribe(client, surveillance.REQUEST_TOPIC, qos=1)
        surveillance.subscribe(client, surveillance.ACK_TOPIC, qos=1)
    else:
        surveillance.connection_failed()
        logging.error("MQTT connect failed. rc=%s", rc)


def on_connect_fail(client, userdata):
    surveillance.connection_failed()
    logging.warning("MQTT connection failed; retrying.")


def on_subscribe(client, userdata, mid, reason_codes, properties=None):
    surveillance.subscribed(mid, reason_codes)


def on_disconnect(client, userdata, flags, rc, properties=None):
    surveillance.disconnected(rc != 0)
    if rc != 0:
        logging.warning("MQTT disconnected unexpectedly (rc=%s). Reconnecting...", rc)
    else:
        logging.info("MQTT disconnected.")


async def main():
    loop = asyncio.get_running_loop()

    client_id = generate_client_id()
    logging.info("Using MQTT client_id: %s", client_id)

    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2, client_id=client_id
    )

    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    client.on_message = lambda c, u, m: on_message(c, u, m, loop)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_subscribe = on_subscribe
    client.on_disconnect = on_disconnect

    try:
        logging.info("Connecting to MQTT broker at %s...", MQTT_BROKER)
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        client.loop_start()
        logging.info("Default color-temp automation running. Press Ctrl+C to exit.")
        while True:
            await asyncio.sleep(1)
            surveillance.tick(client)
    except KeyboardInterrupt:
        logging.info("Shutting down...")
    finally:
        _cancel_pending_default_task("service shutdown")
        with surveillance.lock:
            surveillance.stopping = True
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
