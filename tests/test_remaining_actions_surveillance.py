import asyncio
from datetime import datetime, timedelta
import json
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import RecordingClient, load_script, mqtt_message


SERVICES = (
    "kitchen_early_morning_on",
    "yard_sunrise_automation",
    "yard_sunset_automation",
    "yard_midnight_automation",
    "yard_presence_night_off",
    "presence_check_v2",
    "omada_presence_automation",
)


class RemainingActionSurveillanceTests(unittest.TestCase):
    def test_each_action_subscribes_replies_retries_and_handles_ack(self):
        monitor = load_script("Tools/automation_surveillance.py")
        for name in SERVICES:
            with self.subTest(service=name):
                module = load_script(f"Actions/{name}.py")
                now = [0]
                state = module.Surveillance(name, "action", clock=lambda: now[0], wall_clock=lambda: 1000)
                module.surveillance = state
                client = RecordingClient()
                client.on_connect = getattr(module, "on_connect", None)
                client.on_disconnect = getattr(module, "on_disconnect", None)
                client.on_message = getattr(module, "on_message", None)

                async def exercise():
                    task = module.start_surveillance(client, state)
                    try:
                        client.on_connect(client, None, None, 0)
                        subscribed = {topic: kwargs for topic, _, kwargs in client.subscriptions}
                        self.assertEqual(subscribed[state.REQUEST_TOPIC]["qos"], 1)
                        self.assertEqual(subscribed[state.ACK_TOPIC]["qos"], 1)
                        for mid in list(state.subscription_mids):
                            client.on_subscribe(client, None, mid, [1])
                        client.messages.clear()
                        request = mqtt_message(state.REQUEST_TOPIC, '{"protocol_version":1,"request_id":"first"}')
                        client.on_message(client, None, request)
                        self.assertEqual(len(client.messages), 1)
                        topic, payload, options = client.messages[-1]
                        self.assertEqual(topic, state.RESPONSE_TOPIC)
                        self.assertEqual(options, {"qos": 1, "retain": False})
                        report = monitor.validate_response(payload.encode(), name, "action")
                        self.assertEqual(report["status"], "ok")
                        self.assertEqual(report["response_id"], "first")
                        self.assertIsNone(report["last_success_at"])
                        self.assertEqual(report["error_queue"], {"pending": 0, "dropped": 0})

                        now[0] = 20
                        state.tick(client)
                        self.assertEqual(client.messages[-1][1], payload)
                        client.on_message(client, None, request)
                        self.assertEqual(len(client.messages), 2)
                        ack = mqtt_message(state.ACK_TOPIC, '{"protocol_version":1,"response_id":"first","error_id":null}')
                        client.on_message(client, None, ack)
                        self.assertIsNone(state.outstanding)
                        client.on_disconnect(client, None, None, 1)
                        client.on_connect(client, None, None, 0)
                        self.assertEqual(
                            [event["code"] for event in state.events],
                            ["MQTT_DISCONNECTED", "MQTT_RECONNECTED"],
                        )
                    finally:
                        await module.stop_surveillance(state, task)

                asyncio.run(exercise())

    def test_solar_failure_and_recovery_follow_normal_calculation(self):
        entries = (
            ("kitchen_early_morning_on", "_is_before_sunrise_after_five_am", "sunrise"),
            ("yard_sunrise_automation", "_get_today_sunrise", "sunrise"),
            ("yard_sunset_automation", "_get_sunset_time", "sunset"),
            ("yard_presence_night_off", "_get_today_sunrise", "sunrise"),
        )
        for name, function, key in entries:
            with self.subTest(service=name):
                module = load_script(f"Actions/{name}.py")
                with patch.object(module, "Observer", None):
                    getattr(module, function)()
                    getattr(module, function)()
                value = datetime.now().astimezone() + timedelta(hours=1)
                with patch.object(module, "Observer", return_value=object()), \
                        patch.object(module, "sun", return_value={key: value}):
                    getattr(module, function)()
                self.assertEqual(
                    [event["code"] for event in module.surveillance.events],
                    ["SOLAR_CONFIG_UNAVAILABLE", "SOLAR_CONFIG_RECOVERED"],
                )
                with patch.object(module, "Observer", return_value=object()), \
                        patch.object(module, "sun", side_effect=ValueError("test")):
                    self.assertFalse(getattr(module, function)())
                self.assertEqual(module.surveillance.events[-1]["code"], "SOLAR_CONFIG_UNAVAILABLE")

    def test_publish_failure_is_reported_without_claiming_success(self):
        module = load_script("Actions/yard_midnight_automation.py")
        client = RecordingClient()
        with patch.object(client, "publish", return_value=types.SimpleNamespace(rc=1)):
            module.send_power1_off(client)
        self.assertIsNone(module.surveillance.last_success_at)
        self.assertEqual(module.surveillance.details["accepted_commands"], 0)
        self.assertEqual([event["code"] for event in module.surveillance.events],
                         ["MQTT_PUBLISH_FAILED"])
        module.send_power1_off(client)
        self.assertEqual(module.surveillance.details["accepted_commands"], 2)
        self.assertEqual(module.surveillance.events[-1]["code"], "MQTT_PUBLISH_RECOVERED")

    def test_presence_poll_failure_and_recovery_report_no_personal_data(self):
        module = load_script("Actions/presence_check_v2.py")
        client = RecordingClient()
        api = MagicMock()
        api.fetch_clients.side_effect = [None, []]
        module.create_mqtt_client = MagicMock(return_value=client)
        module.OmadaOpenAPI = MagicMock(return_value=api)
        client.connect_async = MagicMock()
        client.loop_start = MagicMock()
        client.loop_stop = MagicMock()
        client.disconnect = MagicMock()
        sleeps = [0]

        class StopPolling(Exception):
            pass

        async def run_in_thread(function, *args):
            return function(*args)

        async def sleep(_):
            sleeps[0] += 1
            if sleeps[0] == 2:
                raise StopPolling()

        module.asyncio = types.SimpleNamespace(to_thread=run_in_thread, sleep=sleep)
        with patch("builtins.print"):
            with self.assertRaises(StopPolling):
                asyncio.run(module.main())
        self.assertEqual([event["code"] for event in module.surveillance.events],
                         ["CONTROLLER_REQUEST_FAILED", "CONTROLLER_RECOVERED"])
        self.assertEqual(module.surveillance.details, {"successful_polls": 1})
        serialized = json.dumps(list(module.surveillance.events)) + json.dumps(module.surveillance.details)
        for label in module.TARGET_MACS.values():
            self.assertNotIn(label, serialized)
        for mac in module.TARGET_MACS:
            self.assertNotIn(mac, serialized)

    def test_legacy_presence_reports_startup_auth_failure_and_recovers(self):
        module = load_script("Actions/omada_presence_automation.py")
        client = MagicMock()
        session = MagicMock()
        module.requests.Session = MagicMock(return_value=session)
        module.login_to_omada = MagicMock(side_effect=[RuntimeError("test failure"), True])
        module.list_omada_clients = MagicMock(return_value=[])
        module.everyone_is_home = MagicMock(return_value=False)
        sleeps = [0]

        class StopPolling(Exception):
            pass

        async def run_in_thread(function, *args):
            return function(*args)

        async def sleep(_):
            sleeps[0] += 1
            if sleeps[0] == 2:
                raise StopPolling()

        module.asyncio = types.SimpleNamespace(to_thread=run_in_thread, sleep=sleep)
        with patch.object(module.mqtt_client, "Client", return_value=client, create=True), \
                patch.object(module.logging, "exception"):
            with self.assertRaises(StopPolling):
                asyncio.run(module.main())
        self.assertEqual([event["code"] for event in module.surveillance.events],
                         ["CONTROLLER_REQUEST_FAILED", "CONTROLLER_RECOVERED"])
        self.assertEqual(module.surveillance.details, {"successful_polls": 1})
        session.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
