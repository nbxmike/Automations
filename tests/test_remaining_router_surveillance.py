import json
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


ROUTERS = (
    ("basement_spectre_router", "basementGhostly", 1, "zigbee2mqtt/Basement_Oil_Tank_Light/set"),
    ("bugZapper_spectre_router", "bugZapperGhostly", 1, "cmnd/wyzeParkingTree/POWER2"),
    ("christmasTree_spectre_router", "christmasTreeGhostly", 1, "zigbee2mqtt/ikea3_0d1b/set"),
    ("frontyard_spectre_router", "frontyardGhostly", 2, "cmnd/wyzeFrontYard/POWER2"),
    ("kitchen_spectre_router", "kitchenGhostly", 4, "girier01/11/set"),
    ("outdoor_spectre_router", "outdoorGhostly", 2, "cmnd/frontyardGhostly/POWER"),
)


class RemainingRouterSurveillanceTests(unittest.TestCase):
    def test_each_router_reports_normal_work_and_protocol_events(self):
        monitor = load_script("Tools/automation_surveillance.py")
        for name, virtual, forward_count, target in ROUTERS:
            with self.subTest(router=name):
                module = load_script(f"Routers/{name}.py")
                now = [0]
                state = module.RouterSurveillance(name, clock=lambda: now[0], wall_clock=lambda: 1000)
                module.surveillance = state
                client = RecordingClient()
                client.on_connect = module.on_connect
                client.on_disconnect = module.on_disconnect
                client.on_message = module.on_message
                retry_state = module.start_router_surveillance(client, state)
                try:
                    client.on_connect(client, None, None, 0)
                    subscriptions = {topic: options for topic, _, options in client.subscriptions}
                    self.assertEqual(subscriptions[state.REQUEST_TOPIC]["qos"], 1)
                    self.assertEqual(subscriptions[state.ACK_TOPIC]["qos"], 1)
                    expected_topics = getattr(module, "TOPIC_TO_KIND", None)
                    if expected_topics is None:
                        expected_topics = module.TOPIC_TO_DESTINATIONS
                    self.assertTrue(set(expected_topics).issubset(subscriptions))
                    for mid in list(state.subscription_mids):
                        client.on_subscribe(client, None, mid, [1])

                    client.on_message(client, None, mqtt_message(state.REQUEST_TOPIC, "not json"))
                    retained = mqtt_message(state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"retained"}')
                    retained.retain = True
                    client.on_message(client, None, retained)
                    self.assertEqual(client.messages, [])
                    self.assertEqual(state.details["received_commands"], 0)
                    client.on_message(client, None, mqtt_message(f"cmnd/{virtual}/POWER", "ON"))
                    self.assertEqual(len(client.messages), forward_count)
                    client.messages.clear()
                    request = mqtt_message(state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"first"}')
                    client.on_message(client, None, request)
                    topic, payload, options = client.messages[-1]
                    self.assertEqual((topic, options), (state.RESPONSE_TOPIC, {"qos": 1, "retain": False}))
                    report = monitor.validate_response(payload.encode(), name, "router")
                    self.assertEqual(report["status"], "ok")
                    self.assertEqual(report["last_success_at"], 1000)
                    self.assertEqual(report["details"], {
                        "received_commands": 1, "last_command_at": 1000,
                        "last_command_kind": "power_text", "accepted_forwards": forward_count,
                        "failed_forwards": 0, "last_forward_at": 1000,
                        "last_forward_target": target, "last_forward_accepted": True,
                    })
                    self.assertEqual(report["error_queue"], {"pending": 0, "dropped": 0})

                    now[0] = 20
                    state.tick(client)
                    self.assertEqual(client.messages[-1][1], payload)
                    client.on_message(client, None, request)
                    self.assertEqual(len(client.messages), 2)
                    client.on_message(client, None, mqtt_message(
                        state.ACK_TOPIC, '{"protocol_version":1,"response_id":"stale","error_id":null}'
                    ))
                    self.assertIsNotNone(state.outstanding)
                    client.on_message(client, None, mqtt_message(
                        state.ACK_TOPIC, '{"protocol_version":1,"response_id":"first","error_id":null}'
                    ))
                    self.assertIsNone(state.outstanding)
                    client.on_disconnect(client, None, None, 1)
                    client.on_connect(client, None, None, 0)
                    self.assertEqual(
                        [event["code"] for event in state.events],
                        ["MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
                    )
                finally:
                    module.stop_router_surveillance(state, retry_state)

    def test_each_router_reports_failed_and_recovered_forward(self):
        for name, virtual, forward_count, _ in ROUTERS:
            with self.subTest(router=name):
                module = load_script(f"Routers/{name}.py")
                state = module.surveillance
                client = RecordingClient()
                results = [types.SimpleNamespace(rc=4)] * forward_count
                with patch.object(client, "publish", side_effect=results):
                    module.on_message(client, None, mqtt_message(f"cmnd/{virtual}/POWER", "OFF"))
                self.assertEqual(state.details["failed_forwards"], forward_count)
                self.assertEqual(state.details["accepted_forwards"], 0)
                self.assertIsNone(state.last_success_at)
                self.assertFalse(state.details["last_forward_accepted"])
                self.assertEqual([event["code"] for event in state.events], ["MQTT_PUBLISH_FAILED"])
                module.on_message(client, None, mqtt_message(f"cmnd/{virtual}/POWER", "OFF"))
                self.assertEqual(state.details["accepted_forwards"], forward_count)
                self.assertIsNotNone(state.last_success_at)
                self.assertEqual(state.events[-1]["code"], "MQTT_PUBLISH_RECOVERED")

    def test_router_startup_failure_and_subscription_failure(self):
        module = load_script("Routers/basement_spectre_router.py")
        state = module.surveillance
        client = RecordingClient()
        client.on_connect = module.on_connect
        client.on_disconnect = module.on_disconnect
        client.on_message = module.on_message
        retry_state = module.start_router_surveillance(client, state)
        try:
            client.on_connect_fail(client, None)
            client.on_connect_fail(client, None)
            client.on_connect(client, None, None, 0)
            mids = list(state.subscription_mids)
            client.on_subscribe(client, None, mids.pop(), [128])
            for mid in mids:
                client.on_subscribe(client, None, mid, [1])
            client.on_message(client, None, mqtt_message(
                state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"startup"}'
            ))
            response = json.loads(client.messages[-1][1])
            self.assertEqual(response["status"], "startup")
            self.assertEqual(response["error_queue"], {"pending": 2, "dropped": 0})
            self.assertEqual(response["error_report"]["code"], "MQTT_CONNECT_FAILED")
            self.assertEqual(state.events[-1]["code"], "MQTT_SUBSCRIBE_FAILED")
        finally:
            module.stop_router_surveillance(state, retry_state)

    def test_retry_thread_runs_while_network_loop_is_blocked(self):
        module = load_script("Routers/outdoor_spectre_router.py")
        now = [0]
        module.surveillance = module.RouterSurveillance(
            "outdoor_spectre_router", clock=lambda: now[0], wall_clock=lambda: 1000
        )
        client = MagicMock()
        recording_client = RecordingClient()
        client.subscribe.side_effect = recording_client.subscribe
        retransmitted = threading.Event()
        responses = []

        def publish(topic, payload, **kwargs):
            if topic == module.surveillance.RESPONSE_TOPIC:
                responses.append(payload)
                if len(responses) == 2:
                    retransmitted.set()
            return types.SimpleNamespace(rc=0)

        client.publish.side_effect = publish

        def run_loop(**kwargs):
            client.on_connect(client, None, None, 0)
            client.on_message(client, None, mqtt_message(
                module.surveillance.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}'
            ))
            now[0] = 20
            self.assertTrue(retransmitted.wait(3))
            raise KeyboardInterrupt

        client.loop_forever.side_effect = run_loop
        with patch.object(module.mqtt_client, "Client", return_value=client, create=True):
            module.main()
        self.assertEqual(responses[0], responses[1])
        client.disconnect.assert_called_once()

    def test_all_routers_are_discoverable_and_disabled_by_default(self):
        generator = load_script("Tools/build_surveillance_service_list.py")
        discovered, excluded, _ = generator.scan_services(generator.ROOT)
        for name, _, _, _ in ROUTERS:
            with self.subTest(router=name):
                self.assertEqual(discovered[name], "router")
                self.assertNotIn(name, excluded)
                self.assertEqual(
                    generator.update_services([], {name: "router"}),
                    [{"service": name, "role": "router", "enabled": False}],
                )


if __name__ == "__main__":
    unittest.main()
