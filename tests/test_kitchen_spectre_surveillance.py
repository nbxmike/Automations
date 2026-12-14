import json
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


class KitchenSpectreSurveillanceTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Spectres/kitchenSpecter.py")
        self.monitor = load_script("Tools/automation_surveillance.py")
        self.now = 0
        self.wall = 1000
        self.state = self.module.Surveillance(
            clock=lambda: self.now, wall_clock=lambda: self.wall
        )
        self.module.surveillance = self.state
        self.client = RecordingClient()
        self.client.on_connect = self.module.on_connect
        self.client.on_disconnect = self.module.on_disconnect
        self.client.on_message = self.module.on_message
        self.retry_state = self.module.start_sync_surveillance(self.client, self.state)
        self.addCleanup(self.module.stop_sync_surveillance, self.state, self.retry_state)

    def connect(self):
        self.client.on_connect(self.client, None, None, 0)
        for mid in list(self.state.subscription_mids):
            self.client.on_subscribe(self.client, None, mid, [1])

    def request(self, request_id):
        self.client.on_message(
            self.client, None, mqtt_message(self.state.REQUEST_TOPIC, json.dumps({
                "protocol_version": 1, "request_id": request_id,
            })),
        )
        topic, payload, options = self.client.messages[-1]
        self.assertEqual(topic, self.state.RESPONSE_TOPIC)
        self.assertEqual(options, {"qos": 1, "retain": False})
        report = self.monitor.validate_response(payload.encode(), "kitchenSpecter", "spectre")
        return payload, report

    def test_virtual_snapshot_discovery_and_command(self):
        self.connect()
        topics = {topic: options for topic, _, options in self.client.subscriptions}
        self.assertTrue(set(self.module.COMMAND_KINDS).issubset(topics))
        self.assertEqual(topics[self.state.REQUEST_TOPIC]["qos"], 1)
        self.assertEqual(topics[self.state.ACK_TOPIC]["qos"], 1)
        self.client.messages.clear()
        with patch.object(self.module.threading, "Timer"):
            self.client.on_message(self.client, None, mqtt_message(
                self.module.HA_COMMAND_TOPIC, '{"state":"ON","brightness":100,"color_temp":300}'
            ))
        self.client.messages.clear()
        _, report = self.request("one")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["last_success_at"], 1000)
        self.assertEqual(report["details"], {
            "state": "ON", "brightness": 100, "color_temp": 300,
            "received_commands": 1, "last_command_at": 1000,
            "last_command_kind": "ha_set_json", "discovery_accepted": True,
            "successful_state_publications": 2,
        })
        self.assertEqual(report["error_queue"], {"pending": 0, "dropped": 0})

    def test_startup_snapshot_invalid_commands_and_partial_update(self):
        _, startup = self.request("startup")
        self.assertEqual(startup["status"], "startup")
        self.assertIsNone(startup["last_success_at"])
        self.assertIsNone(startup["details"]["discovery_accepted"])
        self.client.messages.clear()
        self.client.on_message(
            self.client, None,
            mqtt_message(self.module.HA_COMMAND_TOPIC, '{"brightness":90,"color_temp":"invalid"}'),
        )
        self.assertEqual(self.client.messages, [])
        _, report = self.request("after-invalid")
        self.assertEqual(report["details"]["brightness"], 90)
        self.assertEqual(report["details"]["color_temp"], self.module.COLOR_TEMP_MAX)
        self.assertEqual(report["details"]["received_commands"], 1)
        self.assertEqual(report["details"]["successful_state_publications"], 0)
        self.assertIsNone(report["last_success_at"])

    def test_publication_failures_and_recovery(self):
        with patch.object(self.client, "publish", return_value=types.SimpleNamespace(rc=4)):
            self.client.on_connect(self.client, None, None, 0)
        self.assertFalse(self.state.details["discovery_accepted"])
        self.assertEqual(self.state.details["successful_state_publications"], 0)
        self.assertIsNone(self.state.last_success_at)
        self.assertEqual([event["code"] for event in self.state.events], ["MQTT_PUBLISH_FAILED"])

        self.wall = 1001
        self.client.on_connect(self.client, None, None, 0)
        self.assertTrue(self.state.details["discovery_accepted"])
        self.assertEqual(self.state.details["successful_state_publications"], 1)
        self.assertEqual(self.state.last_success_at, 1001)
        self.assertEqual(self.state.events[-1]["code"], "MQTT_PUBLISH_RECOVERED")

    def test_partial_state_publish_does_not_count_as_success(self):
        results = [types.SimpleNamespace(rc=0), types.SimpleNamespace(rc=4),
                   types.SimpleNamespace(rc=0), types.SimpleNamespace(rc=0)]
        with patch.object(self.client, "publish", side_effect=results):
            self.module._publish_state(self.client)
        self.assertEqual(self.state.details["successful_state_publications"], 0)
        self.assertIsNone(self.state.last_success_at)

    def test_connection_and_subscription_failure_reported_until_acknowledged(self):
        self.client.on_connect_fail(self.client, None)
        self.client.on_connect_fail(self.client, None)
        self.client.on_connect(self.client, None, None, 0)
        mids = list(self.state.subscription_mids)
        self.client.on_subscribe(self.client, None, mids.pop(), [128])
        for mid in mids:
            self.client.on_subscribe(self.client, None, mid, [1])
        self.client.messages.clear()
        _, report = self.request("startup-failure")
        self.assertEqual(report["status"], "startup")
        self.assertEqual(report["error_queue"], {"pending": 2, "dropped": 0})
        self.assertEqual(report["error_report"]["code"], "MQTT_CONNECT_FAILED")
        self.client.on_message(self.client, None, mqtt_message(self.state.ACK_TOPIC, json.dumps({
            "protocol_version": 1, "response_id": "startup-failure",
            "error_id": report["error_report"]["error_id"],
        })))
        self.assertEqual(self.state.events[0]["code"], "MQTT_SUBSCRIBE_FAILED")

    def test_retries_ack_and_surveillance_messages_are_not_commands(self):
        self.connect()
        self.client.messages.clear()
        self.client.on_message(self.client, None, mqtt_message(self.state.REQUEST_TOPIC, "not json"))
        retained = mqtt_message(self.state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"retained"}')
        retained.retain = True
        self.client.on_message(self.client, None, retained)
        self.assertEqual(self.client.messages, [])
        payload, report = self.request("first")
        self.assertEqual(report["details"]["received_commands"], 0)
        self.now = 20
        self.state.tick(self.client)
        self.assertEqual(self.client.messages[-1][1], payload)
        self.client.on_message(self.client, None, mqtt_message(
            self.state.ACK_TOPIC, '{"protocol_version":1,"response_id":"stale","error_id":null}'
        ))
        self.assertIsNotNone(self.state.outstanding)
        self.client.on_message(self.client, None, mqtt_message(
            self.state.ACK_TOPIC, '{"protocol_version":1,"response_id":"first","error_id":null}'
        ))
        self.assertIsNone(self.state.outstanding)
        self.client.on_disconnect(self.client, None, None, 1)
        self.connect()
        self.assertEqual(
            [event["code"] for event in self.state.events],
            ["MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
        )

    def test_main_retries_while_network_loop_is_running(self):
        module = load_script("Spectres/kitchenSpecter.py")
        now = [0]
        module.surveillance = module.Surveillance(clock=lambda: now[0], wall_clock=lambda: 1000)
        client = MagicMock()
        recording_client = RecordingClient()
        client.subscribe.side_effect = recording_client.subscribe
        retried = threading.Event()
        responses = []

        def publish(topic, payload, **kwargs):
            if topic == module.surveillance.RESPONSE_TOPIC:
                responses.append(payload)
                if len(responses) == 2:
                    retried.set()
            return types.SimpleNamespace(rc=0)

        client.publish.side_effect = publish

        def run_loop(**kwargs):
            client.on_connect(client, None, None, 0)
            client.on_message(client, None, mqtt_message(
                module.surveillance.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}'
            ))
            now[0] = 20
            self.assertTrue(retried.wait(3))
            raise SystemExit(0)

        client.loop_forever.side_effect = run_loop
        with patch.object(module.mqtt_client, "Client", return_value=client, create=True), \
                patch.object(module.signal, "signal"):
            module.main()
        self.assertEqual(responses[0], responses[1])
        client.connect_async.assert_called_once_with(module.MQTT_BROKER, module.MQTT_PORT)
        client.disconnect.assert_called_once()

    def test_scanner_discovers_disabled_spectre(self):
        generator = load_script("Tools/build_surveillance_service_list.py")
        discovered, excluded, _ = generator.scan_services(generator.ROOT)
        self.assertEqual(discovered["kitchenSpecter"], "spectre")
        self.assertNotIn("kitchenSpecter", excluded)
        self.assertEqual(
            generator.update_services([], {"kitchenSpecter": "spectre"}),
            [{"service": "kitchenSpecter", "role": "spectre", "enabled": False}],
        )


if __name__ == "__main__":
    unittest.main()
