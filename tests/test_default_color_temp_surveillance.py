import asyncio
from datetime import datetime, timedelta
import json
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


class DefaultColorTempSurveillanceTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Actions/default_color_temp.py")
        self.monitor = load_script("Tools/automation_surveillance.py")
        self.now = 0
        self.wall = 1000
        self.state = self.module.Surveillance(
            clock=lambda: self.now, wall_clock=lambda: self.wall
        )
        self.module.surveillance = self.state
        self.client = RecordingClient()

    def connect(self):
        self.module.on_connect(self.client, None, None, 0)
        for mid in list(self.state.subscription_mids):
            self.module.on_subscribe(self.client, None, mid, [1])

    def request(self, request_id, retain=False):
        message = mqtt_message(self.state.REQUEST_TOPIC, json.dumps({
            "protocol_version": 1, "request_id": request_id,
        }))
        message.retain = retain
        self.module.on_message(self.client, None, message, None)

    def ack(self, request_id, error_id=None, retain=False):
        message = mqtt_message(self.state.ACK_TOPIC, json.dumps({
            "protocol_version": 1, "response_id": request_id, "error_id": error_id,
        }))
        message.retain = retain
        self.module.on_message(self.client, None, message, None)

    def responses(self):
        return [message for message in self.client.messages
                if message[0] == self.state.RESPONSE_TOPIC]

    def report(self):
        return self.monitor.validate_response(
            self.responses()[-1][1].encode(), "default_color_temp", "action"
        )

    def run_cycle(self):
        with patch.object(self.module.asyncio, "sleep", new_callable=AsyncMock), \
                patch.object(self.module, "_is_nighttime", return_value=False):
            asyncio.run(self.module._apply_defaults_after_delay(self.client))

    def test_subscriptions_and_initial_monitor_compatible_response(self):
        self.connect()
        subscriptions = {topic: kwargs for topic, _, kwargs in self.client.subscriptions}
        self.assertEqual(subscriptions[self.state.REQUEST_TOPIC]["qos"], 1)
        self.assertEqual(subscriptions[self.state.ACK_TOPIC]["qos"], 1)
        self.now = 42
        with patch.object(self.module, "_is_nighttime") as solar_check:
            self.request("request-1")
        solar_check.assert_not_called()
        self.assertEqual(self.responses()[-1][2], {"qos": 1, "retain": False})
        report = self.report()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["uptime_s"], 42)
        self.assertIsNone(report["last_success_at"])
        self.assertEqual(report["details"], {
            "successful_default_cycles": 0,
            "last_brightness": None,
            "last_color_temp": None,
        })
        self.assertEqual(report["error_queue"], {"pending": 0, "dropped": 0})

    def test_cycle_reports_commanded_values_only_after_success(self):
        self.module.last_kitchen_power_state = True
        self.run_cycle()
        commands = list(self.client.messages)
        self.request("first")
        self.assertEqual(self.report()["last_success_at"], 1000)
        self.assertEqual(self.report()["details"], {
            "successful_default_cycles": 1,
            "last_brightness": 200,
            "last_color_temp": 300,
        })
        self.assertEqual(len(commands), 7)
        self.assertEqual(len(self.client.messages), 8)
        self.ack("first")
        self.wall = 1001
        self.module.manual_brightness_seen = True
        self.module.manual_color_temp_seen = True
        self.run_cycle()
        self.request("second")
        self.assertEqual(self.report()["last_success_at"], 1001)
        self.assertEqual(self.report()["details"], {
            "successful_default_cycles": 2,
            "last_brightness": None,
            "last_color_temp": None,
        })

    def test_failed_publish_does_not_count_cycle_and_does_not_skip_other_commands(self):
        self.module.last_kitchen_power_state = True
        calls = []

        def publish(topic, payload, **kwargs):
            calls.append(topic)
            return types.SimpleNamespace(rc=1 if len(calls) == 1 else 0)

        with patch.object(self.client, "publish", side_effect=publish):
            self.run_cycle()
        self.assertEqual(len(calls), 7)
        self.assertEqual(self.state.details["successful_default_cycles"], 0)
        self.assertIsNone(self.state.last_success_at)
        self.assertEqual([event["code"] for event in self.state.events],
                         ["MQTT_PUBLISH_FAILED", "MQTT_PUBLISH_RECOVERED"])

    def test_off_state_and_invalid_messages_do_not_command_devices(self):
        self.module.last_kitchen_power_state = False
        self.run_cycle()
        self.assertEqual(self.client.messages, [])
        self.request("retained", retain=True)
        for payload in ("not json", '{"protocol_version":2,"request_id":"a"}',
                        '{"protocol_version":1}', "x" * 65537):
            self.module.on_message(
                self.client, None, mqtt_message(self.state.REQUEST_TOPIC, payload), None
            )
        self.assertEqual(self.client.messages, [])
        self.assertIsNone(self.state.last_success_at)

    def test_retry_replacement_and_ack_preserve_fifo(self):
        self.state.connected = True
        with self.state.lock:
            self.state._event("TEST", "test", "Test event")
        self.request("first")
        first_payload = self.responses()[-1][1]
        error_id = self.report()["error_report"]["error_id"]
        self.now = 20
        self.state.tick(self.client)
        self.assertEqual(self.responses()[-1][1], first_payload)
        self.request("first")
        self.assertEqual(len(self.responses()), 2)
        self.request("second")
        self.ack("first", error_id)
        self.ack("second", error_id, retain=True)
        self.assertEqual(len(self.state.events), 1)
        self.ack("second", error_id)
        self.assertEqual(len(self.state.events), 0)
        self.request("third")
        self.assertIsNone(self.report()["error_report"])

    def test_reconnect_resubscribes_and_records_one_event_per_transition(self):
        self.module.on_connect_fail(self.client, None)
        self.module.on_connect_fail(self.client, None)
        self.connect()
        self.now = 35
        self.module.on_disconnect(self.client, None, None, 1)
        self.module.on_disconnect(self.client, None, None, 1)
        self.connect()
        self.request("after-reconnect")
        self.assertEqual(self.report()["uptime_s"], 35)
        self.assertEqual([event["code"] for event in self.state.events], [
            "MQTT_CONNECT_FAILED", "MQTT_DISCONNECTED", "MQTT_RECONNECTED",
        ])

    def test_solar_configuration_failure_and_recovery(self):
        with patch.object(self.module, "Observer", None):
            self.assertTrue(self.module._is_nighttime())
            self.assertTrue(self.module._is_nighttime())
        now = datetime.now().astimezone()
        with patch.object(self.module, "Observer", return_value=object()), \
                patch.object(self.module, "sun", return_value={
                    "sunrise": now - timedelta(hours=1),
                    "sunset": now + timedelta(hours=1),
                }):
            self.assertFalse(self.module._is_nighttime())
        self.assertEqual([event["code"] for event in self.state.events],
                         ["SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED"])

    def test_monitor_round_trip(self):
        monitor = self.monitor.SurveillanceMonitor(
            self.client,
            [{"service": "default_color_temp", "role": "action", "enabled": True}],
            MagicMock(),
            clock=lambda: self.now,
        )
        monitor.ready = True
        monitor.next_due = 0
        with self.state.lock:
            self.state._event("TEST", "test", "Test event")
        monitor.tick()
        topic, payload, _ = self.client.messages[-1]
        self.module.on_message(self.client, None, mqtt_message(topic, payload), None)
        topic, payload, _ = self.client.messages[-1]
        monitor.on_message(self.client, None, mqtt_message(topic, payload))
        topic, payload, _ = self.client.messages[-1]
        self.module.on_message(self.client, None, mqtt_message(topic, payload), None)
        self.assertTrue(monitor.pending["default_color_temp"]["received"])
        self.assertIsNone(self.state.outstanding)
        self.assertEqual(len(self.state.events), 0)

    def test_async_main_retries_and_cleans_up(self):
        client = MagicMock()
        with patch.object(self.module.mqtt_client, "Client", return_value=client, create=True), \
                patch.object(self.module.asyncio, "sleep", new_callable=AsyncMock,
                             side_effect=[None, asyncio.CancelledError]), \
                patch.object(self.state, "tick") as tick:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(self.module.main())
        client.connect_async.assert_called_once()
        client.loop_start.assert_called_once()
        tick.assert_called_once_with(client)
        client.loop_stop.assert_called_once()
        client.disconnect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
