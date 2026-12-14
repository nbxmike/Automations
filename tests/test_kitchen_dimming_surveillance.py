import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
import threading
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


class KitchenDimmingSurveillanceTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Actions/kitchen_dimming.py")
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
        mids = list(self.state.subscription_mids)
        for mid in mids:
            self.module.on_subscribe(self.client, None, mid, [1])

    def request(self, request_id, **kwargs):
        payload = json.dumps({"protocol_version": 1, "request_id": request_id})
        message = mqtt_message(self.state.REQUEST_TOPIC, payload)
        for name, value in kwargs.items():
            setattr(message, name, value)
        self.module.on_message(self.client, None, message, None)

    def ack(self, request_id, error_id=None, **kwargs):
        payload = json.dumps({
            "protocol_version": 1, "response_id": request_id, "error_id": error_id,
        })
        message = mqtt_message(self.state.ACK_TOPIC, payload)
        for name, value in kwargs.items():
            setattr(message, name, value)
        self.module.on_message(self.client, None, message, None)

    def responses(self):
        return [message for message in self.client.messages
                if message[0] == self.state.RESPONSE_TOPIC]

    def last_response(self):
        return json.loads(self.responses()[-1][1])

    def test_subscriptions_envelope_and_observed_light_state(self):
        self.connect()
        subscriptions = {topic: kwargs for topic, _, kwargs in self.client.subscriptions}
        self.assertEqual(subscriptions[self.state.REQUEST_TOPIC]["qos"], 1)
        self.assertEqual(subscriptions[self.state.ACK_TOPIC]["qos"], 1)
        self.now = 42
        with patch.object(self.module, "_start_idle_timer_if_needed"):
            self.module.on_message(
                self.client, None,
                mqtt_message(self.module.STRIP_STATE_TOPICS[0], '{"state":"ON","brightness":100}'),
                None,
            )
        self.client.messages.clear()
        self.request("request-1")
        topic, payload, options = self.responses()[-1]
        self.assertEqual(topic, self.state.RESPONSE_TOPIC)
        self.assertEqual(options, {"qos": 1, "retain": False})
        data = self.monitor.validate_response(payload.encode(), "kitchen_dimming", "action")
        self.assertEqual(data["response_id"], "request-1")
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["uptime_s"], 42)
        self.assertEqual(data["last_success_at"], 1000)
        self.assertEqual(data["details"], {"light_state_updates": 1})
        self.assertEqual(data["error_queue"], {"pending": 0, "dropped": 0})
        self.assertEqual(len(self.client.messages), 1)

    def test_startup_snapshot_and_rejected_inputs_do_not_command_devices(self):
        for payload in (
            "not json", "[]", '{"protocol_version":true,"request_id":"x"}',
            '{"protocol_version":2,"request_id":"x"}', '{"protocol_version":1}',
            "[" * 1500 + "]" * 1500,
            "x" * (self.state.MAX_PAYLOAD_BYTES + 1),
        ):
            self.module.on_message(
                self.client, None, mqtt_message(self.state.REQUEST_TOPIC, payload), None
            )
        self.request("retained", retain=True)
        self.assertEqual(self.client.messages, [])
        self.request("valid")
        self.assertEqual(self.last_response()["status"], "startup")
        self.assertIsNone(self.last_response()["last_success_at"])
        self.assertFalse(self.last_response()["mqtt_connected"])

    def test_retry_replacement_stale_acks_and_timeout(self):
        self.state.connected = True
        self.request("first")
        initial = self.responses()[-1][1]
        self.now = 19
        self.state.tick(self.client)
        self.assertEqual(len(self.responses()), 1)
        self.now = 20
        self.state.tick(self.client)
        self.assertEqual(self.responses()[-1][1], initial)
        self.request("first")
        self.assertEqual(len(self.responses()), 2)
        self.request("second")
        self.ack("first")
        self.ack("second", "wrong")
        self.ack("second", retain=True)
        self.assertEqual(self.state.outstanding["id"], "second")
        self.now = 40
        self.state.tick(self.client)
        self.assertEqual(self.responses()[-1][1], self.responses()[-2][1])
        self.ack("second")
        self.now = 100
        self.state.tick(self.client)
        self.assertEqual(len(self.responses()), 4)
        self.request("second")
        self.assertEqual(len(self.responses()), 4)
        self.request("third")
        self.now = 700
        self.state.tick(self.client)
        self.assertIsNone(self.state.outstanding)
        self.assertEqual([event["code"] for event in self.state.events], ["RESPONSE_ACK_TIMEOUT"])
        self.ack("third")
        self.assertEqual(len(self.state.events), 1)

    def test_disconnected_retries_wait_for_reconnect_without_burst(self):
        self.state.connected = True
        self.request("first")
        self.state.connected = False
        self.now = 20
        self.state.tick(self.client)
        self.now = 40
        self.state.tick(self.client)
        self.assertEqual(len(self.responses()), 1)
        self.state.connected = True
        self.now = 60
        self.state.tick(self.client)
        self.assertEqual(len(self.responses()), 2)

    def test_fifo_ack_and_overflow_count_survives_empty_queue(self):
        with self.state.lock:
            for index in range(66):
                self.state._event(f"TEST_{index}", "test", "Test event")
        self.assertEqual(len(self.state.events), 64)
        self.assertEqual(self.state.dropped, 2)
        for index in range(64):
            self.request(f"request-{index}")
            response = self.last_response()
            self.monitor.validate_response(
                self.responses()[-1][1].encode(), "kitchen_dimming", "action"
            )
            self.assertEqual(response["error_report"]["code"], f"TEST_{index}")
            self.assertEqual(response["error_queue"], {"pending": 64 - index, "dropped": 2})
            self.ack(f"request-{index}", response["error_report"]["error_id"])
        self.request("empty")
        self.assertIsNone(self.last_response()["error_report"])
        self.assertEqual(self.last_response()["error_queue"], {"pending": 0, "dropped": 2})

    def test_replacement_and_timeout_keep_unacknowledged_error(self):
        with self.state.lock:
            self.state._event("TEST", "test", "Test event")
        self.request("first")
        error_id = self.last_response()["error_report"]["error_id"]
        self.request("second")
        self.ack("first", error_id)
        self.assertEqual(self.last_response()["error_report"]["error_id"], error_id)
        self.now = 600
        self.state.tick(self.client)
        self.assertEqual([event["code"] for event in self.state.events],
                         ["TEST", "RESPONSE_ACK_TIMEOUT"])
        self.request("third")
        self.assertEqual(self.last_response()["error_report"]["error_id"], error_id)

    def test_timeout_on_full_queue_increments_dropped(self):
        with self.state.lock:
            for index in range(64):
                self.state._event(f"TEST_{index}", "test", "Test event")
        self.request("first")
        self.now = 600
        self.state.tick(self.client)
        self.assertEqual(len(self.state.events), 64)
        self.assertEqual(self.state.dropped, 1)

    def test_connection_transitions_and_recovery(self):
        self.module.on_connect_fail(self.client, None)
        self.module.on_connect_fail(self.client, None)
        self.assertEqual([event["code"] for event in self.state.events], ["MQTT_CONNECT_FAILED"])
        self.connect()
        self.assertEqual(len(self.state.events), 1)
        self.now = 25
        self.module.on_disconnect(self.client, None, None, 1)
        self.module.on_disconnect(self.client, None, None, 1)
        self.module.on_connect_fail(self.client, None)
        self.connect()
        self.request("after-reconnect")
        self.assertEqual(self.last_response()["uptime_s"], 25)
        self.assertEqual(
            [event["code"] for event in self.state.events],
            ["MQTT_CONNECT_FAILED", "MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
        )
        self.state.stopping = True
        self.module.on_disconnect(self.client, None, None, 1)
        self.assertEqual(len(self.state.events), 3)

    def test_rejected_subscription_does_not_mark_ready(self):
        self.module.on_connect(self.client, None, None, 0)
        mids = list(self.state.subscription_mids)
        self.module.on_subscribe(self.client, None, mids[0], [128])
        for mid in mids[1:]:
            self.module.on_subscribe(self.client, None, mid, [1])
        self.assertFalse(self.state.ready)
        self.assertEqual(self.state.events[-1]["code"], "MQTT_SUBSCRIBE_FAILED")

    def test_subscribe_failure_recovers_only_after_all_new_subacks(self):
        original_subscribe = self.client.subscribe

        def fail_one(topic, *args, **kwargs):
            if topic == self.state.ACK_TOPIC:
                return 1, None
            return original_subscribe(topic, *args, **kwargs)

        with patch.object(self.client, "subscribe", side_effect=fail_one):
            self.module.on_connect(self.client, None, None, 0)
        for mid in list(self.state.subscription_mids):
            self.module.on_subscribe(self.client, None, mid, [1])
        self.assertFalse(self.state.ready)
        self.module.on_disconnect(self.client, None, None, 1)
        self.module.on_connect(self.client, None, None, 0)
        mids = list(self.state.subscription_mids)
        for mid in mids[:-1]:
            self.module.on_subscribe(self.client, None, mid, [1])
        self.assertFalse(self.state.ready)
        self.module.on_subscribe(self.client, None, mids[-1], [1])
        self.assertTrue(self.state.ready)
        self.assertEqual(self.state.events[-1]["code"], "MQTT_SUBSCRIBE_RECOVERED")

    def test_publish_failure_and_observed_recovery_are_separate_events(self):
        with patch.object(self.client, "publish", return_value=types.SimpleNamespace(rc=1)):
            self.module._publish_observed(self.client, "test", "data")
            self.module._publish_observed(self.client, "test", "data")
        self.module._publish_observed(self.client, "test", "data")
        self.assertEqual(
            [event["code"] for event in self.state.events],
            ["MQTT_PUBLISH_FAILED", "MQTT_PUBLISH_RECOVERED"],
        )

    def test_timer_failure_and_recovery_are_reported_without_exception_text(self):
        future = MagicMock()
        future.result.side_effect = ValueError("private detail")
        with self.assertLogs(level="ERROR") as logs:
            self.module._log_idle_task_result(future)
        self.assertNotIn("private detail", "\n".join(logs.output))
        future.result.side_effect = None
        self.module._log_idle_task_result(future)
        self.assertEqual(
            [event["code"] for event in self.state.events],
            ["AUTOMATION_TASK_FAILED", "AUTOMATION_TASK_RECOVERED"],
        )

    def test_concurrent_replacement_and_ack_do_not_remove_wrong_error(self):
        for iteration in range(20):
            self.state = self.module.Surveillance(clock=lambda: self.now, wall_clock=lambda: self.wall)
            self.module.surveillance = self.state
            with self.state.lock:
                self.state._event("TEST", "test", "Test event")
            old = f"old-{iteration}"
            new = f"new-{iteration}"
            self.request(old)
            error_id = self.last_response()["error_report"]["error_id"]
            barrier = threading.Barrier(2)

            def replace():
                barrier.wait()
                self.request(new)

            def acknowledge():
                barrier.wait()
                self.ack(old, error_id)

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = [executor.submit(replace), executor.submit(acknowledge)]
                for result in results:
                    result.result()
            self.assertEqual(self.state.outstanding["id"], new)
            current_error = self.state.outstanding["error_id"]
            self.assertEqual(current_error, self.state.events[0]["error_id"] if self.state.events else None)

    def test_monitor_round_trip_ack_removes_reported_error(self):
        recorder = MagicMock()
        monitor = self.monitor.SurveillanceMonitor(
            self.client,
            [{"service": "kitchen_dimming", "role": "action", "enabled": True}],
            recorder,
            clock=lambda: self.now,
        )
        monitor.ready = True
        monitor.next_due = 0
        with self.state.lock:
            self.state._event("TEST", "test", "Test event")
        monitor.tick()
        request_topic, request_payload, _ = self.client.messages[-1]
        self.module.on_message(self.client, None, mqtt_message(request_topic, request_payload), None)
        response_topic, response_payload, _ = self.client.messages[-1]
        monitor.on_message(self.client, None, mqtt_message(response_topic, response_payload))
        ack_topic, ack_payload, _ = self.client.messages[-1]
        self.module.on_message(self.client, None, mqtt_message(ack_topic, ack_payload), None)
        self.assertTrue(monitor.pending["kitchen_dimming"]["received"])
        self.assertIsNone(self.state.outstanding)
        self.assertEqual(len(self.state.events), 0)

    def test_async_main_ticks_and_cleans_up(self):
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
