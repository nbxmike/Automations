# Monitors kitchen presence and light states over MQTT, dimming after vacancy
# and restoring algorithm-dimmed lights after sustained occupancy.
import asyncio
from concurrent.futures import CancelledError as FutureCancelledError
import json
import logging
import socket
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from automation_credentials import MQTT_BROKER, MQTT_PORT, MQTT_PASS, MQTT_USER
from automation_surveillance_support import Surveillance as SurveillanceBase
from automation_surveillance_support import publish_observed
from paho.mqtt import client as mqtt_client

# --- Configuration ---

# Zigbee2MQTT Friendly Names
PRESENCE_SENSOR_TOPIC = "zigbee2mqtt/Kitchen Presence"
STRIP_TOPICS = [
    "zigbee2mqtt/Fridge LED Strip/set",
    "zigbee2mqtt/Sink LED Strip/set",
]
STRIP_STATE_TOPICS = [
    topic[:-4] if topic.endswith("/set") else topic for topic in STRIP_TOPICS
]
DIMMER_SET_TOPIC = "girier01/11/set"
DIMMER_STATE_TOPIC = "girier01/11/get"
# Tasmota CCT strip: Dimmer is 0-100 and CT is 153-500 mireds. Its state is
# tracked internally on the 0-254 scale under TASMOTA_STRIP_STATE_KEY.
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
KITCHEN_VIRTUAL_DEVICE_NAMES = (
    "kitchenGhostly",
)
MANUAL_POWER_TRIGGER_STATE_TOPICS = {
    f"stat/{device_name}/manuallyTriggeredPower"
    for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}
MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS = {
    f"stat/{device_name}/manuallyTriggeredBrightness"
    for device_name in KITCHEN_VIRTUAL_DEVICE_NAMES
}
LIGHT_STATE_TOPICS = STRIP_STATE_TOPICS + [DIMMER_STATE_TOPIC]
TRACKED_LIGHT_KEYS = LIGHT_STATE_TOPICS + [TASMOTA_STRIP_STATE_KEY]
SET_TO_STATE_TOPIC = {
    set_topic: state_topic
    for set_topic, state_topic in zip(STRIP_TOPICS, STRIP_STATE_TOPICS)
}
SET_TO_STATE_TOPIC[DIMMER_SET_TOPIC] = DIMMER_STATE_TOPIC

# Automation Settings
IDLE_TIMEOUT = 300     # Time in seconds (5 minutes) before dimming
DIM_BRIGHTNESS = 38    # Dimmed to 15% brightness level (0-254)
OCCUPIED_BRIGHTEN_DELAY = 90 # brightening after 1.5 minutes of occupancy
BRIGHTEN_BRIGHTNESS = 204  # Approximately 80% of the 0-254 level range
WARM_COLOR_TEMP = 500  # Warmest color temp setting in mireds
TRANSITION_SECONDS = 3  # Smooth brightness ramp duration for supported devices
ASSUME_EMPTY_WHEN_PRESENCE_UNKNOWN = True

# Logging Setup
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")


class Surveillance(SurveillanceBase):
    def __init__(self, clock=None, wall_clock=None):
        super().__init__("kitchen_dimming", "action", clock, wall_clock)
        self.details["light_state_updates"] = 0

    def light_update(self):
        with self.lock:
            self.last_success_at = int(self.wall_clock())
            self.details["light_state_updates"] += 1


surveillance = Surveillance()


def _publish_observed(client, topic, payload):
    return publish_observed(client, topic, payload, surveillance)


idle_task = None
presence_task = None
last_presence_state: Optional[bool] = None
strip_power_state: Dict[str, Optional[bool]] = {
    topic: None for topic in TRACKED_LIGHT_KEYS
}
light_brightness: Dict[str, Optional[int]] = {
    topic: None for topic in TRACKED_LIGHT_KEYS
}
light_change_sources: Dict[str, Optional[str]] = {
    topic: None for topic in TRACKED_LIGHT_KEYS
}
auto_command_pending: Dict[str, bool] = {topic: False for topic in TRACKED_LIGHT_KEYS}
algorithm_dimmed: Dict[str, bool] = {topic: False for topic in TRACKED_LIGHT_KEYS}
manual_dim_cycle_active = False


# Randomly assigned during development; static per implementation for readable,
# consistent logs. Re-randomize at least when using this script as a new-program template.
MQTT_CLIENT_ID_SUFFIX = "debcd190"


def generate_client_id():
    """Build a descriptive, stable MQTT client ID for this host and script."""
    hostname = socket.gethostname()
    fixed_label = "KitchenDim"
    return f"{hostname}_{fixed_label}_{MQTT_CLIENT_ID_SUFFIX}"


def _zigbee_to_tasmota_dimmer(brightness):
    if brightness <= 0:
        return 0
    return max(1, min(100, round(brightness * 100 / ZIGBEE_BRIGHTNESS_MAX)))


def _tasmota_dimmer_to_zigbee(dimmer):
    return max(0, min(ZIGBEE_BRIGHTNESS_MAX, round(dimmer * ZIGBEE_BRIGHTNESS_MAX / 100)))


def _tasmota_light_command(command):
    """Prefix a light command with one-shot fade settings (Speed is 0.5s steps)."""
    speed = max(1, min(40, round(TRANSITION_SECONDS * 2)))
    return f"Fade2 1; Speed2 {speed}; {command}"


def _publish_tasmota_strip(client, brightness, color_temp=None):
    commands = [_tasmota_light_command(f"Dimmer {_zigbee_to_tasmota_dimmer(brightness)}")]
    if color_temp is not None:
        tasmota_ct = max(TASMOTA_CT_MIN, min(TASMOTA_CT_MAX, color_temp))
        commands.append(_tasmota_light_command(f"CT {tasmota_ct}"))
    backlog = "; ".join(commands)
    _publish_observed(client, TASMOTA_STRIP_BACKLOG_TOPIC, backlog)
    return backlog


def send_dim_command(client):
    """Dim tracked lights that are on, preserving CCT control for the strips."""
    payload = json.dumps(
        {
            "brightness": DIM_BRIGHTNESS,
            "color_temp": WARM_COLOR_TEMP,
            "transition": TRANSITION_SECONDS,
        }
    )
    dim_targets = [
        set_topic
        for set_topic in STRIP_TOPICS
        if _needs_brightness_command(
            SET_TO_STATE_TOPIC[set_topic], DIM_BRIGHTNESS
        )
    ]
    dimmer_needs_command = _needs_brightness_command(
        DIMMER_STATE_TOPIC, DIM_BRIGHTNESS
    )
    tasmota_needs_command = _needs_brightness_command(
        TASMOTA_STRIP_STATE_KEY, DIM_BRIGHTNESS
    )

    if not dim_targets and not dimmer_needs_command and not tasmota_needs_command:
        logging.info("No tracked lights are on. Skipping dim command.")
        return

    if tasmota_needs_command:
        backlog = _publish_tasmota_strip(client, DIM_BRIGHTNESS, WARM_COLOR_TEMP)
        algorithm_dimmed[TASMOTA_STRIP_STATE_KEY] = True
        auto_command_pending[TASMOTA_STRIP_STATE_KEY] = True
        light_change_sources[TASMOTA_STRIP_STATE_KEY] = "auto"
        logging.info(
            "Sent dim command to %s: %s", TASMOTA_STRIP_BACKLOG_TOPIC, backlog
        )

    for topic in dim_targets:
        _publish_observed(client, topic, payload)
        state_topic = SET_TO_STATE_TOPIC[topic]
        algorithm_dimmed[state_topic] = True
        auto_command_pending[state_topic] = True
        light_change_sources[state_topic] = "auto"
        logging.info(
            f"Sent dim command to {topic}: Brightness={DIM_BRIGHTNESS}, ColorTemp={WARM_COLOR_TEMP}"
        )

    if dimmer_needs_command:
        _publish_observed(
            client,
            DIMMER_SET_TOPIC,
            json.dumps(
                {
                    "brightness": DIM_BRIGHTNESS,
                    "transition": TRANSITION_SECONDS,
                }
            ),
        )
        algorithm_dimmed[DIMMER_STATE_TOPIC] = True
        auto_command_pending[DIMMER_STATE_TOPIC] = True
        light_change_sources[DIMMER_STATE_TOPIC] = "auto"
        logging.info(
            f"Sent dim command to {DIMMER_SET_TOPIC}: Brightness={DIM_BRIGHTNESS}"
        )


def send_brighten_command(client):
    """Raise any tracked on-lights that are below the target brightness."""
    targets = [
        set_topic
        for set_topic in STRIP_TOPICS
        if _needs_brightness_command(
            SET_TO_STATE_TOPIC[set_topic], BRIGHTEN_BRIGHTNESS, brighten=True
        )
    ]

    for topic in targets:
        _publish_observed(
            client,
            topic,
            json.dumps(
                {
                    "brightness": BRIGHTEN_BRIGHTNESS,
                    "transition": TRANSITION_SECONDS,
                }
            ),
        )
        state_topic = SET_TO_STATE_TOPIC[topic]
        algorithm_dimmed[state_topic] = False
        auto_command_pending[state_topic] = True
        light_change_sources[state_topic] = "auto"
        logging.info("Raised kitchen light %s to brightness %s", topic, BRIGHTEN_BRIGHTNESS)

    if _needs_brightness_command(
        TASMOTA_STRIP_STATE_KEY, BRIGHTEN_BRIGHTNESS, brighten=True
    ):
        backlog = _publish_tasmota_strip(client, BRIGHTEN_BRIGHTNESS)
        algorithm_dimmed[TASMOTA_STRIP_STATE_KEY] = False
        auto_command_pending[TASMOTA_STRIP_STATE_KEY] = True
        light_change_sources[TASMOTA_STRIP_STATE_KEY] = "auto"
        logging.info(
            "Raised kitchen light %s: %s", TASMOTA_STRIP_BACKLOG_TOPIC, backlog
        )

    if _needs_brightness_command(
        DIMMER_STATE_TOPIC, BRIGHTEN_BRIGHTNESS, brighten=True
    ):
        _publish_observed(
            client,
            DIMMER_SET_TOPIC,
            json.dumps(
                {
                    "brightness": BRIGHTEN_BRIGHTNESS,
                    "transition": TRANSITION_SECONDS,
                }
            ),
        )
        algorithm_dimmed[DIMMER_STATE_TOPIC] = False
        auto_command_pending[DIMMER_STATE_TOPIC] = True
        light_change_sources[DIMMER_STATE_TOPIC] = "auto"
        logging.info(
            "Raised kitchen dimmer %s to brightness %s",
            DIMMER_SET_TOPIC,
            BRIGHTEN_BRIGHTNESS,
        )


def _cancel_presence_timer_if_running(reason):
    global presence_task
    if presence_task and not presence_task.done():
        presence_task.cancel()
        logging.info("Presence recovery timer cancelled: %s", reason)


def _start_presence_timer_if_needed(client, loop):
    global presence_task
    if not _any_light_on():
        return
    if manual_dim_cycle_active:
        logging.info(
            "Presence recovery timer suppressed during active manual dim cycle."
        )
        return
    if presence_task is None or presence_task.done():
        presence_task = asyncio.run_coroutine_threadsafe(
            handle_occupied(client), loop
        )
        presence_task.add_done_callback(_log_idle_task_result)
        logging.info("Presence recovery timer started: %ss", OCCUPIED_BRIGHTEN_DELAY)


def _log_idle_task_result(future):
    """Log unexpected idle-task failures so the service never fails silently."""
    try:
        future.result()
    except FutureCancelledError:
        logging.info("Idle timer task cancelled.")
    except Exception:
        surveillance.task_result(False)
        logging.error("Idle timer task failed unexpectedly.")
    else:
        surveillance.task_result(True)


def _any_light_on():
    return any(state is True for state in strip_power_state.values())


def _presence_is_empty_for_automation():
    """Return True when automation should treat room as empty."""
    if last_presence_state is False:
        return True
    if last_presence_state is None and ASSUME_EMPTY_WHEN_PRESENCE_UNKNOWN:
        return True
    return False


def _start_idle_timer_if_needed(client, loop, reason, restart_if_active=False):
    """Start the idle timer once for the current empty-room cycle."""
    global idle_task
    if idle_task is not None and not idle_task.done():
        if not restart_if_active:
            logging.info("Idle timer already active; ignoring duplicate start request: %s", reason)
            return
        _cancel_idle_timer_if_running(f"restarting idle timer for: {reason}")
    idle_task = asyncio.run_coroutine_threadsafe(handle_idle(client), loop)
    idle_task.add_done_callback(_log_idle_task_result)
    logging.info("Idle timer started: %s", reason)


def _cancel_idle_timer_if_running(reason):
    global idle_task
    if idle_task and not idle_task.done():
        idle_task.cancel()
        logging.info("Idle timer cancelled: %s", reason)


def _extract_presence(data):
    """Return presence bool when available, otherwise None."""
    presence_value = data.get("presence")
    if presence_value is None:
        presence_value = data.get("occupancy")
    if presence_value is None:
        return None
    return bool(presence_value)


def _needs_brightness_command(state_topic, target, brighten=False):
    """Target unknown devices blindly; otherwise compare only devices that are on."""
    if strip_power_state.get(state_topic) is False:
        return False

    current_brightness = light_brightness.get(state_topic)
    if current_brightness is None:
        return True
    if state_topic == TASMOTA_STRIP_STATE_KEY:
        # Compare against what the 0-100 Dimmer can actually report back.
        target = _tasmota_dimmer_to_zigbee(_zigbee_to_tasmota_dimmer(target))
    if brighten:
        return current_brightness < target
    return current_brightness > target


def _extract_light_status(data) -> Tuple[Optional[bool], Optional[int]]:
    """Return known power and brightness values independently when available."""
    if isinstance(data, (int, float)):
        brightness = int(data)
        return brightness > 0, brightness

    if not isinstance(data, dict):
        return None, None

    is_on = None
    state = data.get("state")
    if isinstance(state, str):
        state_upper = state.upper()
        if state_upper == "ON":
            is_on = True
        elif state_upper == "OFF":
            is_on = False

    brightness = data.get("brightness")
    if isinstance(brightness, (int, float)):
        brightness = int(brightness)
        if is_on is None:
            is_on = brightness > 0
        return is_on, brightness

    return is_on, None


def _extract_tasmota_light_status(data) -> Tuple[Optional[bool], Optional[int]]:
    """Return power and 0-254 brightness from a Tasmota RESULT/STATE payload."""
    if not isinstance(data, dict):
        return None, None

    is_on = None
    for key in ("POWER", "POWER1"):
        state = data.get(key)
        if isinstance(state, str) and state.upper() in {"ON", "OFF"}:
            is_on = state.upper() == "ON"
            break

    brightness = None
    dimmer = data.get("Dimmer")
    if isinstance(dimmer, (int, float)):
        brightness = _tasmota_dimmer_to_zigbee(dimmer)

    return is_on, brightness


async def handle_idle(client):
    """Wait for 1 minute, then dim the lights."""
    try:
        logging.info(
            "Idle timer: starting %ss countdown (room empty, lights on).",
            IDLE_TIMEOUT,
        )
        await asyncio.sleep(IDLE_TIMEOUT)
        logging.info("Idle timer expired: dimming kitchen lights.")
        send_dim_command(client)
    except asyncio.CancelledError:
        logging.info("Idle timer cancelled before completion.")


async def handle_occupied(client):
    """Wait for continuous occupancy, then brighten eligible lights."""
    try:
        await asyncio.sleep(OCCUPIED_BRIGHTEN_DELAY)
        if last_presence_state is not True:
            logging.info("Occupancy ended before the brightening timer completed.")
            return
        send_brighten_command(client)
    except asyncio.CancelledError:
        logging.info("Occupied brightening timer cancelled before completion.")


def on_message(client, userdata, msg, loop):
    """Handle incoming MQTT messages from the presence sensor."""
    global idle_task, last_presence_state, manual_dim_cycle_active
    if msg.topic in (surveillance.REQUEST_TOPIC, surveillance.ACK_TOPIC):
        surveillance.message(client, msg)
        return
    try:
        raw_payload = msg.payload.decode(errors="replace").strip()

        if msg.topic in MANUAL_POWER_TRIGGER_STATE_TOPICS:
            if raw_payload.upper() in {"ON", "TRUE", "1", "YES"}:
                logging.info("Manual virtual kitchen ON/OFF event observed on %s.", msg.topic)
            return

        if msg.topic in MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS:
            if raw_payload.upper() in {"ON", "TRUE", "1", "YES"}:
                manual_dim_cycle_active = True
                for topic in algorithm_dimmed:
                    algorithm_dimmed[topic] = False
                _cancel_presence_timer_if_running("Alexa manual intervention")
                logging.info(
                    "Manual dim cycle enabled via virtual kitchen device; auto-brightening suppressed."
                )
            return

        data = json.loads(raw_payload)

        if msg.topic == PRESENCE_SENSOR_TOPIC:
            is_present = _extract_presence(data)
            if is_present is None:
                return

            # Ignore duplicate state messages to avoid timer churn.
            if last_presence_state is not None and is_present == last_presence_state:
                return

            last_presence_state = is_present

            if is_present:
                _cancel_idle_timer_if_running("presence detected")
                _start_presence_timer_if_needed(client, loop)
            elif _any_light_on():
                if manual_dim_cycle_active:
                    manual_dim_cycle_active = False
                    logging.info(
                        "Manual dim cycle cleared after vacancy; auto-brightening re-enabled."
                    )
                _cancel_presence_timer_if_running("presence cleared")
                _start_idle_timer_if_needed(client, loop, "room empty and light on")
            else:
                if manual_dim_cycle_active:
                    manual_dim_cycle_active = False
                    logging.info(
                        "Manual dim cycle cleared after vacancy; auto-brightening re-enabled."
                    )
                _cancel_presence_timer_if_running("presence cleared")
                logging.info("Room empty, lights are off; idle timer not started.")

        elif msg.topic in LIGHT_STATE_TOPICS or msg.topic in TASMOTA_STRIP_STATE_TOPICS:
            if msg.topic in TASMOTA_STRIP_STATE_TOPICS:
                light_key = TASMOTA_STRIP_STATE_KEY
                light_is_on, brightness = _extract_tasmota_light_status(data)
                if light_is_on is None and brightness is None:
                    # Tasmota RESULT also carries replies such as Fade2/Speed2.
                    return
            else:
                light_key = msg.topic
                light_is_on, brightness = _extract_light_status(data)
                if light_is_on is None and brightness is None:
                    logging.info("Ignoring light update without state data on %s", msg.topic)
                    return

            surveillance.light_update()
            previous_state = strip_power_state.get(light_key)
            previous_brightness = light_brightness.get(light_key)
            if light_is_on is not None:
                strip_power_state[light_key] = light_is_on
            if brightness is not None:
                light_brightness[light_key] = brightness

            if light_is_on is None:
                light_is_on = strip_power_state.get(light_key)
            if (
                last_presence_state is True
                and light_is_on is True
                and (
                    previous_state is not True
                    or _needs_brightness_command(light_key, BRIGHTEN_BRIGHTNESS, brighten=True)
                )
            ):
                _start_presence_timer_if_needed(client, loop)
            if (
                previous_state == strip_power_state.get(light_key)
                and previous_brightness == light_brightness.get(light_key)
            ):
                return

            if auto_command_pending.get(light_key, False):
                light_change_sources[light_key] = "auto"
                auto_command_pending[light_key] = False
            else:
                light_change_sources[light_key] = "manual"

            if light_is_on is False:
                algorithm_dimmed[light_key] = False
            if previous_state != strip_power_state.get(light_key):
                state_label = "ON" if light_is_on else "OFF"
                logging.info("Light state: %s -> %s", light_key, state_label)
            if previous_brightness != light_brightness.get(light_key):
                logging.info(
                    "Light brightness: %s -> %s",
                    light_key,
                    light_brightness[light_key],
                )

            if light_is_on and _presence_is_empty_for_automation():
                change_source = light_change_sources.get(light_key)
                if change_source == "auto":
                    logging.info(
                        "Light on after automated change; ignoring idle restart for %s",
                        light_key,
                    )
                else:
                    reason = "light turned on while room is empty"
                    if last_presence_state is None:
                        reason = "light turned on with unknown presence (treated as empty)"
                    _start_idle_timer_if_needed(client, loop, reason)
            elif not _any_light_on():
                _cancel_idle_timer_if_running("all tracked lights are off")
            elif light_is_on:
                logging.info("Light turned on while occupied; idle timer not started.")

    except json.JSONDecodeError:
        logging.error("Failed to parse JSON payload from MQTT message.")
    except Exception:
        logging.exception("Unhandled error in MQTT message handler.")


def on_connect(client, userdata, flags, rc, properties=None):
    """Subscribe on every (re)connect so the service recovers from broker drops."""
    if rc == 0:
        surveillance.connection_succeeded()
        logging.info("MQTT connected.")
        if surveillance.subscribe(client, PRESENCE_SENSOR_TOPIC):
            logging.info("Requested subscription to %s", PRESENCE_SENSOR_TOPIC)
        for topic in LIGHT_STATE_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        for topic in TASMOTA_STRIP_STATE_TOPICS:
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        if _publish_observed(client, TASMOTA_STRIP_STATE_REQUEST_TOPIC, "").rc == 0:
            logging.info("Requested state from %s", TASMOTA_STRIP_STATE_REQUEST_TOPIC)
        for topic in sorted(MANUAL_POWER_TRIGGER_STATE_TOPICS):
            if surveillance.subscribe(client, topic):
                logging.info("Requested subscription to %s", topic)
        for topic in sorted(MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS):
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

    # Initialize MQTT Client
    # If this script is reused for a different automation, adjust the fixed
    # label in generate_client_id() so the client_id remains descriptive.
    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2, client_id=client_id
    )

    # Set Credentials
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    # Attach message handler
    client.on_message = lambda c, u, m: on_message(c, u, m, loop)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_subscribe = on_subscribe
    client.on_disconnect = on_disconnect

    try:
        logging.info("Connecting to MQTT broker at %s...", MQTT_BROKER)
        client.connect_async(MQTT_BROKER, MQTT_PORT)
        client.loop_start()
        logging.info("Automation script running. Press Ctrl+C to exit.")
        while True:
            await asyncio.sleep(1)
            surveillance.tick(client)
    except KeyboardInterrupt:
        logging.info("Shutting down...")
    finally:
        with surveillance.lock:
            surveillance.stopping = True
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())