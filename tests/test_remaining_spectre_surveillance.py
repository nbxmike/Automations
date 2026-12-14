from contextlib import nullcontext
import json
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


DIMMABLE = (
    "BackyardSpecter", "backGardenSpectre", "basementSpectre", "diningRoomSpectre",
    "frontyardSpectre", "livingRoomSpectre", "masterBedroomSpecter", "outdoorSpecter",
)
ON_OFF = ("arrivalOverride", "bugZapperSpectre", "christmasTreeSpectre")


class RemainingSpectreSurveillanceTests(unittest.TestCase):
    def setup_spectre(self, name):
        module = load_script(f"Spectres/{name}.py")
        now = [0]
        state = module.Surveillance(clock=lambda: now[0], wall_clock=lambda: 1000)
        module.surveillance = state
        client = RecordingClient()
        client.on_connect = module.on_connect
        client.on_disconnect = module.on_disconnect
        client.on_message = module.on_message
        retry_state = module.start_sync_surveillance(client, state)
        return module, state, client, now, retry_state

    def test_each_spectre_reports_virtual_state_and_protocol(self):
        monitor = load_script("Tools/automation_surveillance.py")
        for name in DIMMABLE + ON_OFF:
            with self.subTest(spectre=name):
                module, state, client, now, retry_state = self.setup_spectre(name)
                try:
                    client.on_connect(client, None, None, 0)
                    subscriptions = {topic: options for topic, _, options in client.subscriptions}
                    self.assertTrue(set(module.COMMAND_KINDS).issubset(subscriptions))
                    self.assertEqual(subscriptions[state.REQUEST_TOPIC]["qos"], 1)
                    self.assertEqual(subscriptions[state.ACK_TOPIC]["qos"], 1)
                    for mid in list(state.subscription_mids):
                        client.on_subscribe(client, None, mid, [1])
                    client.messages.clear()
                    invalid = mqtt_message(state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"retained"}')
                    invalid.retain = True
                    client.on_message(client, None, invalid)
                    client.on_message(client, None, mqtt_message(state.REQUEST_TOPIC, "not json"))
                    self.assertEqual(client.messages, [])
                    timer = patch.object(module.threading, "Timer") if name in DIMMABLE else nullcontext()
                    with timer:
                        client.on_message(client, None, mqtt_message(module.POWER_TOPIC, "ON"))
                    expected_state_count = 4 if name in DIMMABLE else 3
                    state_publications = [item for item in client.messages if item[0] == module.HA_STATE_TOPIC]
                    self.assertEqual(len(state_publications), 1)
                    self.assertTrue(state_publications[0][2]["retain"])
                    self.assertEqual(json.loads(state_publications[0][1])["state"], "ON")
                    self.assertEqual(state.details["successful_state_publications"], 2)
                    state_topics = {
                        item[0] for item in client.messages
                        if item[0] in {
                            f"stat/{module.DEVICE_NAME}/POWER", f"stat/{module.DEVICE_NAME}/STATE",
                            f"stat/{module.DEVICE_NAME}/brightness", f"stat/{module.DEVICE_NAME}/colorTemp",
                            module.HA_STATE_TOPIC,
                        }
                    }
                    self.assertEqual(len(state_topics), expected_state_count)
                    if name in DIMMABLE:
                        self.assertIn(
                            (module.POWER_MANUAL_TOPIC, "ON", {"retain": True}), client.messages
                        )
                    client.messages.clear()
                    request = mqtt_message(state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"one"}')
                    client.on_message(client, None, request)
                    topic, payload, options = client.messages[-1]
                    self.assertEqual((topic, options), (state.RESPONSE_TOPIC, {"qos": 1, "retain": False}))
                    report = monitor.validate_response(payload.encode(), name, "spectre")
                    self.assertEqual(report["status"], "ok")
                    self.assertEqual(report["last_success_at"], 1000)
                    expected = {
                        "state": "ON", "received_commands": 1,
                        "last_command_at": 1000, "last_command_kind": "power_text",
                        "discovery_accepted": True, "successful_state_publications": 2,
                    }
                    if name in DIMMABLE:
                        expected.update(brightness=127, color_temp=module.COLOR_TEMP_MAX)
                    self.assertEqual(report["details"], expected)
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
                        state.ACK_TOPIC, '{"protocol_version":1,"response_id":"one","error_id":null}'
                    ))
                    self.assertIsNone(state.outstanding)
                    client.on_disconnect(client, None, None, 1)
                    client.on_connect(client, None, None, 0)
                    self.assertEqual(
                        [event["code"] for event in state.events],
                        ["MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
                    )
                finally:
                    module.stop_sync_surveillance(state, retry_state)

    def test_dimmable_commands_and_partial_invalid_input(self):
        for name in DIMMABLE:
            with self.subTest(spectre=name):
                module, state, client, _, retry_state = self.setup_spectre(name)
                try:
                    with patch.object(module.threading, "Timer"):
                        client.on_message(client, None, mqtt_message(
                            module.HA_COMMAND_TOPIC, '{"state":"ON","brightness":100,"color_temp":300}'
                        ))
                        self.assertEqual(state.details["state"], "ON")
                        self.assertEqual(state.details["brightness"], 100)
                        self.assertEqual(state.details["color_temp"], 300)
                        self.assertEqual(state.details["successful_state_publications"], 1)
                        for topic in (module.POWER_MANUAL_TOPIC, module.BRIGHTNESS_MANUAL_TOPIC,
                                      module.COLOR_TEMP_MANUAL_TOPIC):
                            self.assertIn((topic, "ON", {"retain": True}), client.messages)
                        client.on_message(client, None, mqtt_message(
                            module.HA_COMMAND_TOPIC, '{"brightness":90,"color_temp":"invalid"}'
                        ))
                    self.assertEqual(state.details["brightness"], 90)
                    self.assertEqual(state.details["color_temp"], 300)
                    self.assertEqual(state.details["received_commands"], 2)
                    self.assertEqual(state.details["successful_state_publications"], 1)
                finally:
                    module.stop_sync_surveillance(state, retry_state)

    def test_local_publication_failure_and_recovery(self):
        for name in DIMMABLE + ON_OFF:
            with self.subTest(spectre=name):
                module, state, client, _, retry_state = self.setup_spectre(name)
                try:
                    with patch.object(client, "publish", return_value=types.SimpleNamespace(rc=4)):
                        client.on_connect(client, None, None, 0)
                    self.assertFalse(state.details["discovery_accepted"])
                    self.assertEqual(state.details["successful_state_publications"], 0)
                    self.assertIsNone(state.last_success_at)
                    self.assertEqual([event["code"] for event in state.events], ["MQTT_PUBLISH_FAILED"])
                    client.on_connect(client, None, None, 0)
                    self.assertTrue(state.details["discovery_accepted"])
                    self.assertEqual(state.details["successful_state_publications"], 1)
                    self.assertEqual(state.last_success_at, 1000)
                    self.assertEqual(state.events[-1]["code"], "MQTT_PUBLISH_RECOVERED")
                finally:
                    module.stop_sync_surveillance(state, retry_state)

    def test_partial_publication_does_not_count_as_success(self):
        for name in (DIMMABLE[0], ON_OFF[0]):
            with self.subTest(spectre=name):
                module, state, client, _, retry_state = self.setup_spectre(name)
                try:
                    count = 4 if name in DIMMABLE else 3
                    results = [types.SimpleNamespace(rc=0) for _ in range(count)]
                    results[1].rc = 4
                    with patch.object(client, "publish", side_effect=results):
                        module._publish_state(client)
                    self.assertEqual(state.details["successful_state_publications"], 0)
                    self.assertIsNone(state.last_success_at)
                finally:
                    module.stop_sync_surveillance(state, retry_state)

    def test_subscription_failure_and_error_ack(self):
        module, state, client, _, retry_state = self.setup_spectre(ON_OFF[0])
        try:
            client.on_connect_fail(client, None)
            client.on_connect_fail(client, None)
            client.on_connect(client, None, None, 0)
            mids = list(state.subscription_mids)
            client.on_subscribe(client, None, mids.pop(), [128])
            for mid in mids:
                client.on_subscribe(client, None, mid, [1])
            client.messages.clear()
            client.on_message(client, None, mqtt_message(
                state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}'
            ))
            response = json.loads(client.messages[-1][1])
            self.assertEqual(response["status"], "startup")
            self.assertEqual(response["error_queue"], {"pending": 2, "dropped": 0})
            self.assertEqual(response["error_report"]["code"], "MQTT_CONNECT_FAILED")
            client.on_message(client, None, mqtt_message(state.ACK_TOPIC, json.dumps({
                "protocol_version": 1, "response_id": "x",
                "error_id": response["error_report"]["error_id"],
            })))
            self.assertEqual(state.events[0]["code"], "MQTT_SUBSCRIBE_FAILED")
        finally:
            module.stop_sync_surveillance(state, retry_state)

    def test_each_spectre_retries_initial_connection_and_cleans_up(self):
        for name in DIMMABLE + ON_OFF:
            with self.subTest(spectre=name):
                module = load_script(f"Spectres/{name}.py")
                client = MagicMock()
                client.loop_forever.side_effect = SystemExit(0)
                with patch.object(module.mqtt_client, "Client", return_value=client, create=True), \
                        patch.object(module.signal, "signal"):
                    module.main()
                client.connect_async.assert_called_once_with(module.MQTT_BROKER, module.MQTT_PORT)
                client.loop_forever.assert_called_once_with(retry_first_connection=True)
                client.disconnect.assert_called_once_with()
                self.assertTrue(module.surveillance.stopping)

    def test_sync_retry_runs_while_network_loop_is_blocked(self):
        module = load_script(f"Spectres/{ON_OFF[0]}.py")
        now = [0]
        module.surveillance = module.Surveillance(clock=lambda: now[0], wall_clock=lambda: 1000)
        client = MagicMock()
        client.subscribe.side_effect = RecordingClient().subscribe
        retried = threading.Event()
        responses = []

        def publish(topic, payload, **kwargs):
            if topic == module.surveillance.RESPONSE_TOPIC:
                responses.append(payload)
                if len(responses) == 2:
                    retried.set()
            return types.SimpleNamespace(rc=0)

        def run_loop(**kwargs):
            client.on_connect(client, None, None, 0)
            client.on_message(client, None, mqtt_message(
                module.surveillance.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"x"}'
            ))
            now[0] = 20
            self.assertTrue(retried.wait(3))
            raise SystemExit(0)

        client.publish.side_effect = publish
        client.loop_forever.side_effect = run_loop
        with patch.object(module.mqtt_client, "Client", return_value=client, create=True), \
                patch.object(module.signal, "signal"):
            module.main()
        self.assertEqual(responses[0], responses[1])

    def test_scanner_discovers_all_disabled_by_default(self):
        generator = load_script("Tools/build_surveillance_service_list.py")
        discovered, excluded, _ = generator.scan_services(generator.ROOT)
        for name in DIMMABLE + ON_OFF:
            with self.subTest(spectre=name):
                self.assertEqual(discovered[name], "spectre")
                self.assertNotIn(name, excluded)
                self.assertEqual(generator.update_services([], {name: "spectre"}), [
                    {"service": name, "role": "spectre", "enabled": False}
                ])


if __name__ == "__main__":
    unittest.main()
