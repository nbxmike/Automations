import json
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


class BackyardRouterSurveillanceTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Routers/backyard_spectre_router.py")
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

    def request(self, request_id):
        self.module.on_message(
            self.client, None,
            mqtt_message(self.state.REQUEST_TOPIC, json.dumps({
                "protocol_version": 1, "request_id": request_id,
            })),
        )
        return self.client.messages[-1]

    def test_subscriptions_report_and_ack_are_separate_from_routing(self):
        self.connect()
        subscriptions = {topic: kwargs for topic, _, kwargs in self.client.subscriptions}
        self.assertEqual(subscriptions[self.state.REQUEST_TOPIC]["qos"], 1)
        self.assertEqual(subscriptions[self.state.ACK_TOPIC]["qos"], 1)
        self.assertTrue(set(self.module.TOPIC_TO_KIND).issubset(subscriptions))

        self.module.on_message(
            self.client, None, mqtt_message("cmnd/backyardGhostly/POWER", "ON")
        )
        self.assertEqual(len(self.client.messages), 5)
        self.client.messages.clear()
        topic, payload, options = self.request("first")
        self.assertEqual(topic, self.state.RESPONSE_TOPIC)
        self.assertEqual(options, {"qos": 1, "retain": False})
        report = self.monitor.validate_response(
            payload.encode(), "backyard_spectre_router", "router"
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["last_success_at"], 1000)
        self.assertEqual(report["details"], {
            "received_commands": 1, "last_command_at": 1000,
            "last_command_kind": "power_text", "accepted_forwards": 5,
            "failed_forwards": 0, "last_forward_at": 1000,
            "last_forward_target": self.module.GARDEN_PATH_SET_TOPIC,
            "last_forward_accepted": True,
        })
        self.assertEqual(report["error_queue"], {"pending": 0, "dropped": 0})

        self.now = 20
        self.state.tick(self.client)
        self.assertEqual(self.client.messages[-1][1], payload)
        self.module.on_message(
            self.client, None, mqtt_message(self.state.ACK_TOPIC, json.dumps({
                "protocol_version": 1, "response_id": "first", "error_id": None,
            })),
        )
        self.assertIsNone(self.state.outstanding)
        self.assertEqual(len(self.client.messages), 2)

    def test_invalid_commands_and_publish_failure_are_distinguished(self):
        self.connect()
        self.module.on_message(
            self.client, None,
            mqtt_message("lights/backyardGhostly/set", '{"state":"invalid"}'),
        )
        self.assertEqual(self.state.details["received_commands"], 1)
        self.assertEqual(self.state.details["accepted_forwards"], 0)
        self.assertIsNone(self.state.last_success_at)
        self.assertEqual(self.client.messages, [])

        with patch.object(self.client, "publish", return_value=types.SimpleNamespace(rc=4)):
            self.module.on_message(
                self.client, None, mqtt_message("cmnd/backyardGhostly/POWER", "OFF")
            )
        self.assertEqual(self.state.details["failed_forwards"], 1)
        self.assertFalse(self.state.details["last_forward_accepted"])
        self.assertIsNone(self.state.last_success_at)
        self.assertEqual(self.state.events[0]["code"], "MQTT_PUBLISH_FAILED")

        self.wall = 1001
        self.module.on_message(
            self.client, None, mqtt_message("cmnd/backyardGhostly/POWER", "OFF")
        )
        self.assertEqual(self.state.details["accepted_forwards"], 1)
        self.assertEqual(self.state.last_success_at, 1001)
        self.assertEqual(self.state.events[-1]["code"], "MQTT_PUBLISH_RECOVERED")

    def test_publish_exception_is_recorded_and_propagated(self):
        with patch.object(self.client, "publish", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                self.module.route_backyard_spectre_command(
                    self.client, "cmnd/backyardGhostly/POWER", "OFF"
                )
        self.assertEqual(self.state.details["failed_forwards"], 1)
        self.assertEqual(self.state.events[0]["code"], "MQTT_PUBLISH_FAILED")
        self.assertIsNone(self.state.last_success_at)

    def test_reconnect_and_rejected_surveillance_requests(self):
        self.connect()
        for payload in ("not json", '{"protocol_version":2,"request_id":"x"}'):
            self.module.on_message(
                self.client, None, mqtt_message(self.state.REQUEST_TOPIC, payload)
            )
        retained = mqtt_message(self.state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}')
        retained.retain = True
        self.module.on_message(self.client, None, retained)
        self.assertEqual(self.client.messages, [])
        self.module.on_disconnect(self.client, None, None, 1)
        self.connect()
        self.assertEqual(
            [event["code"] for event in self.state.events],
            ["MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
        )

    def test_subscription_failure_and_error_acknowledgment(self):
        self.module.on_connect_fail(self.client, None)
        self.module.on_connect_fail(self.client, None)
        self.assertEqual([event["code"] for event in self.state.events], ["MQTT_CONNECT_FAILED"])
        self.module.on_connect(self.client, None, None, 0)
        mids = list(self.state.subscription_mids)
        self.module.on_subscribe(self.client, None, mids.pop(), [128])
        for mid in mids:
            self.module.on_subscribe(self.client, None, mid, [1])
        _, payload, _ = self.request("startup")
        report = self.monitor.validate_response(
            payload.encode(), "backyard_spectre_router", "router"
        )
        self.assertEqual(report["status"], "startup")
        self.assertEqual(report["error_report"]["code"], "MQTT_CONNECT_FAILED")
        self.assertEqual(report["error_queue"]["pending"], 2)
        self.module.on_message(
            self.client, None, mqtt_message(self.state.ACK_TOPIC, json.dumps({
                "protocol_version": 1, "response_id": "startup",
                "error_id": report["error_report"]["error_id"],
            })),
        )
        self.assertEqual(self.state.events[0]["code"], "MQTT_SUBSCRIBE_FAILED")

    def test_router_is_discoverable_but_not_automatically_enabled(self):
        generator = load_script("Tools/build_surveillance_service_list.py")
        discovered, excluded, _ = generator.scan_services(generator.ROOT)
        name = "backyard_spectre_router"
        self.assertEqual(discovered[name], "router")
        self.assertNotIn(name, excluded)
        entries = generator.update_services([], {name: discovered[name]})
        self.assertEqual(entries, [{"service": name, "role": "router", "enabled": False}])

    def test_main_retries_while_mqtt_loop_is_running(self):
        client = MagicMock()
        client.subscribe.side_effect = self.client.subscribe
        retried = threading.Event()
        original_publish = self.client.publish
        responses = []

        def publish(topic, payload, **kwargs):
            result = original_publish(topic, payload, **kwargs)
            if topic == self.state.RESPONSE_TOPIC:
                responses.append(payload)
                if len(responses) == 2:
                    retried.set()
            return result

        client.publish.side_effect = publish

        def run_loop(**kwargs):
            client.on_connect(client, None, None, 0)
            client.on_message(
                client, None,
                mqtt_message(self.state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}'),
            )
            self.now = 20
            self.assertTrue(retried.wait(3), "response was not retried")
            raise KeyboardInterrupt

        client.loop_forever.side_effect = run_loop
        with patch.object(self.module.mqtt_client, "Client", return_value=client, create=True):
            self.module.main()
        self.assertEqual(responses[0], responses[1])
        client.loop_forever.assert_called_once_with(retry_first_connection=True)
        client.disconnect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
