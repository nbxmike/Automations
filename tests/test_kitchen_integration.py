import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name, path):
    credentials = types.ModuleType("automation_credentials")
    for key in ("MQTT_BROKER", "MQTT_PORT", "MQTT_USER", "MQTT_PASS"):
        setattr(credentials, key, None)
    paho = types.ModuleType("paho")
    mqtt = types.ModuleType("paho.mqtt")
    mqtt.client = types.ModuleType("paho.mqtt.client")
    modules = {
        "automation_credentials": credentials,
        "paho": paho,
        "paho.mqtt": mqtt,
        "paho.mqtt.client": mqtt.client,
    }
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class RecordingClient:
    def __init__(self):
        self.messages = []

    def publish(self, topic, payload, **kwargs):
        self.messages.append((topic, str(payload)))
        return types.SimpleNamespace(rc=0)


def message(topic, payload):
    return types.SimpleNamespace(topic=topic, payload=payload.encode())


def close_scheduled(coroutine, loop):
    coroutine.close()
    future = MagicMock()
    future.done.return_value = False
    return future


class KitchenIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.spectre = load_script("kitchen_spectre_test", "Spectres/kitchenSpecter.py")
        self.defaults = load_script("kitchen_defaults_test", "Actions/default_color_temp.py")
        self.dimming = load_script("kitchen_dimming_test", "Actions/kitchen_dimming.py")

    def test_explicit_json_settings_survive_manual_on_window(self):
        virtual_client = RecordingClient()
        defaults_client = RecordingClient()
        with patch.object(self.spectre.threading, "Timer"):
            self.spectre._handle_json_command(
                virtual_client, json.dumps({"state": "ON", "brightness": 100, "color_temp": 300})
            )
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled):
            for topic, payload in virtual_client.messages:
                self.defaults.on_message(defaults_client, None, message(topic, payload), None)

        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            asyncio.run(self.defaults._apply_defaults_after_delay(defaults_client))
        self.assertEqual(defaults_client.messages, [])

    def test_state_arriving_after_occupancy_starts_recovery_once(self):
        dimming = self.dimming
        client = RecordingClient()
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled) as schedule:
            dimming.on_message(client, None, message(dimming.PRESENCE_SENSOR_TOPIC, '{"presence":true}'), None)
            self.assertEqual(schedule.call_count, 0)
            state = '{"POWER":"ON","Dimmer":15,"CT":500}'
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[0], state), None)
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[1], state), None)
            self.assertEqual(schedule.call_count, 1)

    def test_on_without_explicit_settings_still_applies_defaults(self):
        virtual_client = RecordingClient()
        defaults_client = RecordingClient()
        with patch.object(self.spectre.threading, "Timer"):
            self.spectre._handle_json_command(virtual_client, '{"state":"ON"}')
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled):
            for topic, payload in virtual_client.messages:
                self.defaults.on_message(defaults_client, None, message(topic, payload), None)

        with patch.object(asyncio, "sleep", new_callable=AsyncMock), patch.object(
            self.defaults, "_is_nighttime", return_value=True
        ):
            asyncio.run(self.defaults._apply_defaults_after_delay(defaults_client))
        payloads = [payload for topic, payload in defaults_client.messages
                    if topic == self.defaults.TASMOTA_STRIP_BACKLOG_TOPIC]
        self.assertEqual(payloads, ["Fade2 1; Speed2 6; Dimmer 79", "Fade2 1; Speed2 6; CT 500"])

    def test_explicit_brightness_does_not_suppress_color_default(self):
        virtual_client = RecordingClient()
        defaults_client = RecordingClient()
        with patch.object(self.spectre.threading, "Timer"):
            self.spectre._handle_json_command(virtual_client, '{"state":"ON","brightness":100}')
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled):
            for topic, payload in virtual_client.messages:
                self.defaults.on_message(defaults_client, None, message(topic, payload), None)

        with patch.object(asyncio, "sleep", new_callable=AsyncMock), patch.object(
            self.defaults, "_is_nighttime", return_value=True
        ):
            asyncio.run(self.defaults._apply_defaults_after_delay(defaults_client))
        payloads = [payload for topic, payload in defaults_client.messages
                    if topic == self.defaults.TASMOTA_STRIP_BACKLOG_TOPIC]
        self.assertEqual(payloads, ["Fade2 1; Speed2 6; CT 500"])

    def test_manual_brightness_still_suppresses_late_state_recovery(self):
        dimming = self.dimming
        client = RecordingClient()
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled) as schedule:
            dimming.on_message(client, None, message(dimming.PRESENCE_SENSOR_TOPIC, '{"presence":true}'), None)
            dimming.on_message(
                client, None, message(next(iter(dimming.MANUAL_BRIGHTNESS_TRIGGER_STATE_TOPICS)), "ON"), None
            )
            dimming.on_message(
                client, None,
                message(dimming.TASMOTA_STRIP_STATE_TOPICS[0], '{"POWER":"ON","Dimmer":15,"CT":500}'),
                None,
            )
            self.assertEqual(schedule.call_count, 0)

    def test_dim_strip_reconnect_during_occupancy_restarts_recovery(self):
        dimming = self.dimming
        client = RecordingClient()
        dimming.last_presence_state = True
        dimming.strip_power_state[dimming.TASMOTA_STRIP_STATE_KEY] = True
        dimming.light_brightness[dimming.TASMOTA_STRIP_STATE_KEY] = 51
        dimming.presence_task = MagicMock()
        dimming.presence_task.done.return_value = True
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled) as schedule:
            state = '{"POWER":"ON","Dimmer":20,"CT":500}'
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[0], state), None)
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[1], state), None)
            self.assertEqual(schedule.call_count, 1)

    def test_bright_strip_reconnect_does_not_restart_recovery(self):
        dimming = self.dimming
        client = RecordingClient()
        dimming.last_presence_state = True
        dimming.strip_power_state[dimming.TASMOTA_STRIP_STATE_KEY] = True
        dimming.light_brightness[dimming.TASMOTA_STRIP_STATE_KEY] = 203
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled) as schedule:
            state = '{"POWER":"ON","Dimmer":80,"CT":500}'
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[0], state), None)
            self.assertEqual(schedule.call_count, 0)

    def test_manual_brightness_suppresses_dim_strip_reconnect_recovery(self):
        dimming = self.dimming
        client = RecordingClient()
        dimming.last_presence_state = True
        dimming.manual_dim_cycle_active = True
        dimming.strip_power_state[dimming.TASMOTA_STRIP_STATE_KEY] = True
        dimming.light_brightness[dimming.TASMOTA_STRIP_STATE_KEY] = 51
        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=close_scheduled) as schedule:
            state = '{"POWER":"ON","Dimmer":20,"CT":500}'
            dimming.on_message(client, None, message(dimming.TASMOTA_STRIP_STATE_TOPICS[0], state), None)
            self.assertEqual(schedule.call_count, 0)


if __name__ == "__main__":
    unittest.main()
