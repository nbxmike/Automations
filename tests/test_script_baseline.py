import ast
import asyncio
from contextlib import nullcontext
from datetime import date
import importlib.util
import inspect
import json
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from script_test_support import (
    ROOT,
    RecordingClient,
    load_script,
    mqtt_message,
    production_scripts,
)


class ScriptInventoryTests(unittest.TestCase):
    def test_all_python_sources_compile_without_loading_credentials(self):
        paths = [
            path
            for path in ROOT.rglob("*.py")
            if not any(part in {".git", "__pycache__"} for part in path.parts)
        ]
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT)):
                compile(path.read_text(encoding="utf-8"), str(path), "exec")

    def test_every_production_script_imports_and_has_an_entry_point(self):
        scripts = production_scripts()
        self.assertEqual(len(scripts), 35)
        for path in scripts:
            with self.subTest(path=path.relative_to(ROOT)):
                module = load_script(path)
                self.assertTrue(callable(getattr(module, "main", None)))

    def test_successful_mqtt_connect_reinstalls_subscriptions(self):
        for path in production_scripts():
            module = load_script(path)
            connect = getattr(module, "on_connect", None)
            if connect is None:
                continue
            client = RecordingClient()
            with self.subTest(path=path.relative_to(ROOT)):
                connect(client, None, None, 0)
                if callable(getattr(module, "on_message", None)):
                    self.assertTrue(client.subscriptions)

    def test_role_scripts_import_credentials_from_their_repository_root(self):
        credential_values = {
            "MQTT_BROKER": "127.0.0.1",
            "MQTT_PORT": 1883,
            "MQTT_USER": "test-user",
            "MQTT_PASS": "test-password",
            "OMADA_BASE_URL": "https://controller.invalid:8043",
            "OMADA_CLIENT_ID": "test-client",
            "OMADA_CLIENT_SECRET": "test-secret",
            "OMADA_OMADAC_ID": "test-omadac",
            "OMADA_SITE_ID": "test-site",
            "OMADA_SITE_NAME": "test-site",
            "OMADA_USERNAME": "test-user",
            "OMADA_PASSWORD": "test-password",
        }
        source_paths = [
            path
            for directory in ("Actions", "Routers", "Spectres")
            for path in sorted((ROOT / directory).glob("*.py"))
        ]
        for source_path in source_paths:
            relative_path = source_path.relative_to(ROOT)
            with self.subTest(path=relative_path), tempfile.TemporaryDirectory() as directory:
                temporary_root = Path(directory)
                temporary_script = temporary_root / relative_path
                temporary_script.parent.mkdir(parents=True)
                shutil.copyfile(source_path, temporary_script)
                shutil.copyfile(
                    ROOT / "automation_surveillance_support.py",
                    temporary_root / "automation_surveillance_support.py",
                )
                credentials_file = temporary_root / "automation_credentials.py"
                credentials_file.write_text(
                    "".join(
                        f"{name} = {value!r}\n"
                        for name, value in credential_values.items()
                    ),
                    encoding="utf-8",
                )

                paho = types.ModuleType("paho")
                mqtt = types.ModuleType("paho.mqtt")
                mqtt_client = types.ModuleType("paho.mqtt.client")
                mqtt_client.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
                mqtt.client = mqtt_client
                requests = types.ModuleType("requests")
                requests.Session = object
                fake_modules = {
                    "paho": paho,
                    "paho.mqtt": mqtt,
                    "paho.mqtt.client": mqtt_client,
                    "requests": requests,
                }
                isolated_path = []
                for entry in sys.path:
                    candidate = Path(entry or Path.cwd()).resolve()
                    if candidate != ROOT and ROOT not in candidate.parents:
                        isolated_path.append(entry)

                module_name = f"isolated_{relative_path.parent}_{relative_path.stem}".replace(
                    "\\", "_"
                ).replace("/", "_")
                spec = importlib.util.spec_from_file_location(
                    module_name, temporary_script
                )
                self.assertIsNotNone(spec)
                self.assertIsNotNone(spec.loader)
                module = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, fake_modules), patch.object(
                    sys, "path", isolated_path
                ):
                    sys.modules.pop("automation_credentials", None)
                    sys.modules.pop("automation_surveillance_support", None)
                    sys.modules[module_name] = module
                    try:
                        spec.loader.exec_module(module)
                        imported_credentials = sys.modules["automation_credentials"]
                        self.assertEqual(
                            Path(imported_credentials.__file__).resolve(),
                            credentials_file.resolve(),
                        )
                        self.assertEqual(module.ROOT_DIR, temporary_root.resolve())
                        self.assertEqual(
                            Path(sys.modules["automation_surveillance_support"].__file__).resolve(),
                            (temporary_root / "automation_surveillance_support.py").resolve(),
                        )
                    finally:
                        sys.modules.pop(module_name, None)
                        sys.modules.pop("automation_credentials", None)

    def test_role_entry_points_follow_their_lifecycle_patterns(self):
        for path in sorted((ROOT / "Actions").glob("*.py")):
            with self.subTest(path=path.name):
                self.assertTrue(
                    inspect.iscoroutinefunction(load_script(path).main)
                )
        for directory in ("Routers", "Spectres"):
            for path in sorted((ROOT / directory).glob("*.py")):
                with self.subTest(path=f"{directory}/{path.name}"):
                    self.assertFalse(
                        inspect.iscoroutinefunction(load_script(path).main)
                    )


class SpectreBaselineTests(unittest.TestCase):
    def test_each_spectre_publishes_power_state_when_commanded_on(self):
        for path in sorted((ROOT / "Spectres").glob("*.py")):
            module = load_script(path)
            client = RecordingClient()
            timer_patch = (
                patch.object(module.threading, "Timer")
                if hasattr(module, "threading")
                else nullcontext()
            )
            with self.subTest(path=path.name), timer_patch:
                module.on_connect(client, None, None, 0)
                self.assertIn(
                    module.HA_DISCOVERY_TOPIC,
                    [topic for topic, _, _ in client.messages],
                )
                client.messages.clear()
                module.on_message(
                    client, None, mqtt_message(module.POWER_TOPIC, "ON")
                )
                self.assertIn(
                    (f"stat/{module.DEVICE_NAME}/POWER", "ON"),
                    [(topic, payload) for topic, payload, _ in client.messages],
                )
                state_messages = [
                    payload
                    for topic, payload, _ in client.messages
                    if topic == module.HA_STATE_TOPIC
                ]
                self.assertTrue(state_messages)
                self.assertEqual(json.loads(state_messages[-1])["state"], "ON")


class RouterBaselineTests(unittest.TestCase):
    def test_all_routers_use_loop_forever_and_disconnect_on_shutdown(self):
        for path in sorted((ROOT / "Routers").glob("*.py")):
            module = load_script(path)
            client = MagicMock()
            client.loop_forever.side_effect = KeyboardInterrupt
            with self.subTest(path=path.name), patch.object(
                module.mqtt_client, "Client", return_value=client, create=True
            ):
                module.main()
                client.connect_async.assert_called_once_with(
                    module.MQTT_BROKER, module.MQTT_PORT
                )
                client.loop_forever.assert_called_once_with(retry_first_connection=True)
                client.loop_start.assert_not_called()
                client.disconnect.assert_called_once_with()

    def test_backyard_on_fans_out_and_off_only_disables_first_outlet(self):
        module = load_script("Routers/backyard_spectre_router.py")
        on_client = RecordingClient()
        module.route_backyard_spectre_command(
            on_client, "cmnd/backyardGhostly/POWER", "ON"
        )
        self.assertEqual(
            {topic for topic, _, _ in on_client.messages},
            {
                "cmnd/wyzeParkingTree/POWER1",
                "cmnd/wyzeParkingTree/POWER2",
                "zigbee2mqtt/GardenLights/set",
                "zigbee2mqtt/BackDoor/set",
                "zigbee2mqtt/gardenPath/set",
            },
        )

        off_client = RecordingClient()
        module.route_backyard_spectre_command(
            off_client, "cmnd/backyardGhostly/POWER", "OFF"
        )
        self.assertEqual(
            [(topic, payload) for topic, payload, _ in off_client.messages],
            [("cmnd/wyzeParkingTree/POWER1", "OFF")],
        )

    def test_basement_routes_virtual_json_to_zigbee2mqtt(self):
        module = load_script("Routers/basement_spectre_router.py")
        client = RecordingClient()
        module.on_message(
            client,
            None,
            mqtt_message("lights/basementGhostly/set", '{"state":"ON","brightness":100}'),
        )
        self.assertEqual(len(client.messages), 1)
        topic, payload, _ = client.messages[0]
        self.assertEqual(topic, "zigbee2mqtt/Basement_Oil_Tank_Light/set")
        self.assertEqual(json.loads(payload), {"state": "ON", "brightness": 100})

    def test_bug_zapper_routes_only_to_second_outlet(self):
        module = load_script("Routers/bugZapper_spectre_router.py")
        client = RecordingClient()
        module.route_bug_zapper_spectre_command(
            client, "lights/bugZapperGhostly/set", '{"state":"OFF"}'
        )
        self.assertEqual(
            [(topic, payload) for topic, payload, _ in client.messages],
            [("cmnd/wyzeParkingTree/POWER2", "OFF")],
        )

    def test_christmas_tree_routes_on_off_to_zigbee2mqtt(self):
        module = load_script("Routers/christmasTree_spectre_router.py")
        for topic, payload, expected_state in (
            ("lights/christmasTreeGhostly/set", '{"state":"ON"}', "ON"),
            ("cmnd/christmasTreeGhostly/POWER", "OFF", "OFF"),
        ):
            with self.subTest(topic=topic, expected_state=expected_state):
                client = RecordingClient()
                module.route_christmas_tree_spectre_command(
                    client, topic, payload
                )
                self.assertEqual(len(client.messages), 1)
                routed_topic, routed_payload, _ = client.messages[0]
                self.assertEqual(
                    routed_topic,
                    "zigbee2mqtt/ikea3_0d1b/set",
                )
                self.assertEqual(
                    json.loads(routed_payload),
                    {"state": expected_state},
                )

    def test_frontyard_level_command_turns_both_outlets_on(self):
        module = load_script("Routers/frontyard_spectre_router.py")
        client = RecordingClient()
        module.route_frontyard_spectre_command(
            client, "lights/frontyardGhostly/set", '{"brightness":127}'
        )
        self.assertEqual(
            [(topic, payload) for topic, payload, _ in client.messages],
            [
                ("cmnd/wyzeFrontYard/POWER1", "ON"),
                ("cmnd/wyzeFrontYard/POWER2", "ON"),
            ],
        )

    def test_kitchen_routes_virtual_settings_to_all_physical_controllers(self):
        module = load_script("Routers/kitchen_spectre_router.py")
        client = RecordingClient()
        module.on_message(
            client,
            None,
            mqtt_message("lights/kitchenGhostly/set", '{"state":"ON","brightness":100}'),
        )
        topics = {topic for topic, _, _ in client.messages}
        self.assertEqual(
            topics,
            {
                "zigbee2mqtt/Fridge LED Strip/set",
                "zigbee2mqtt/Sink LED Strip/set",
                "cmnd/KitchenCombinedStrip/Backlog0",
                "girier01/11/set",
            },
        )
        strip_payload = json.loads(
            next(payload for topic, payload, _ in client.messages
                 if topic == "zigbee2mqtt/Fridge LED Strip/set")
        )
        self.assertEqual(strip_payload["brightness"], 100)

    def test_outdoor_router_preserves_payload_for_both_yard_routers(self):
        module = load_script("Routers/outdoor_spectre_router.py")
        client = RecordingClient()
        module.route_outdoor_spectre_command(
            client, "cmnd/outdoorGhostly/POWER", b"ON"
        )
        self.assertEqual(
            [(topic, payload) for topic, payload, _ in client.messages],
            [
                ("cmnd/backyardGhostly/POWER", b"ON"),
                ("cmnd/frontyardGhostly/POWER", b"ON"),
            ],
        )


class ActionBaselineTests(unittest.TestCase):
    def test_presence_checker_runs_api_polling_off_loop_and_cleans_up(self):
        module = load_script("Actions/presence_check_v2.py")
        client = MagicMock()
        api = MagicMock()
        api.fetch_clients.return_value = None
        module.create_mqtt_client = MagicMock(return_value=client)
        module.OmadaOpenAPI = MagicMock(return_value=api)
        thread_calls = []

        class StopPolling(Exception):
            pass

        async def run_in_thread(function, *args):
            thread_calls.append((function, args))
            return function(*args)

        async def stop_polling(_):
            raise StopPolling

        module.asyncio = types.SimpleNamespace(
            to_thread=run_in_thread,
            sleep=stop_polling,
        )
        with self.assertRaises(StopPolling):
            asyncio.run(module.main())

        self.assertIn((api.fetch_clients, (module.SITE_ID,)), thread_calls)
        client.connect_async.assert_called_once_with(module.MQTT_BROKER, module.MQTT_PORT)
        client.loop_start.assert_called_once_with()
        client.loop_stop.assert_called_once_with()
        client.disconnect.assert_called_once_with()

    def test_omada_action_offloads_controller_calls_and_cleans_up(self):
        module = load_script("Actions/omada_presence_automation.py")
        client = MagicMock()
        session = MagicMock()
        module.requests.Session = MagicMock(return_value=session)
        module.login_to_omada = MagicMock()
        module.list_omada_clients = MagicMock(return_value=[])
        module.everyone_is_home = MagicMock(return_value=False)
        thread_calls = []

        class StopPolling(Exception):
            pass

        async def run_in_thread(function, *args):
            thread_calls.append(function)
            return function(*args)

        async def stop_polling(_):
            raise StopPolling

        module.asyncio = types.SimpleNamespace(
            to_thread=run_in_thread,
            sleep=stop_polling,
        )
        with self.assertRaises(StopPolling), patch.object(
            module.mqtt_client, "Client", return_value=client, create=True
        ):
            asyncio.run(module.main())

        self.assertEqual(
            thread_calls,
            [module.login_to_omada, module.list_omada_clients],
        )
        client.loop_start.assert_called_once_with()
        client.loop_stop.assert_called_once_with()
        client.disconnect.assert_called_once_with()
        session.close.assert_called_once_with()

    def test_sunset_weather_dependent_action_is_offloaded(self):
        module = load_script("Actions/yard_sunset_automation.py")
        client = MagicMock()
        module._get_sunset_time = MagicMock(
            return_value=module.datetime.now().astimezone()
        )
        module.sunset_triggered = False
        module.send_sunset_on_command = MagicMock()
        thread_calls = []

        class StopPolling(Exception):
            pass

        async def run_in_thread(function, *args):
            thread_calls.append((function, args))
            return function(*args)

        async def stop_polling(_):
            raise StopPolling

        module.asyncio = types.SimpleNamespace(
            to_thread=run_in_thread,
            sleep=stop_polling,
        )
        with self.assertRaises(StopPolling), patch.object(
            module.mqtt_client, "Client", return_value=client, create=True
        ):
            asyncio.run(module.main())

        self.assertEqual(
            thread_calls,
            [(module.send_sunset_on_command, (client,))],
        )
        module.send_sunset_on_command.assert_called_once_with(client)
        client.loop_stop.assert_called_once_with()
        client.disconnect.assert_called_once_with()

    def test_default_color_temperature_converts_zigbee_brightness(self):
        module = load_script("Actions/default_color_temp.py")
        self.assertEqual(module._zigbee_to_tasmota_dimmer(127), 50)
        self.assertTrue(module._normalize_bool("ON"))
        self.assertIsNone(module._normalize_bool("unknown"))

    def test_early_morning_turns_on_only_unknown_or_off_targets(self):
        module = load_script("Actions/kitchen_early_morning_on.py")
        client = RecordingClient()
        module.device_state.clear()
        module.send_early_morning_on_command(client)
        messages = {topic: payload for topic, payload, _ in client.messages}
        self.assertEqual(
            json.loads(messages["zigbee2mqtt/Fridge LED Strip/set"])["state"],
            "ON",
        )
        self.assertEqual(
            messages["cmnd/KitchenCombinedStrip/Backlog0"],
            "Dimmer 50; CT 500",
        )
        self.assertEqual(messages["cmnd/wyzeParkingTree/POWER1"], "ON")
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER1"], "ON")
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER2"], "ON")

        already_on = RecordingClient()
        module.device_state["zigbee2mqtt/Fridge LED Strip"] = True
        module.send_early_morning_on_command(already_on)
        self.assertNotIn(
            "zigbee2mqtt/Fridge LED Strip/set",
            {topic for topic, _, _ in already_on.messages},
        )

    def test_omada_action_requires_every_expected_client_online(self):
        module = load_script("Actions/omada_presence_automation.py")
        with patch.object(module, "EXPECTED_CLIENTS", ["test-device"]):
            self.assertTrue(
                module.everyone_is_home(
                    [{"name": "test-device", "online": True}]
                )
            )
            self.assertFalse(
                module.everyone_is_home(
                    [{"name": "test-device", "online": False}]
                )
            )

    def test_presence_checker_publishes_retained_per_person_and_summary(self):
        module = load_script("Actions/presence_check_v2.py")
        topic_map = module.build_phone_topic_map(
            {
                "00:00:00:00:00:01": "Taylor Home",
                "00:00:00:00:00:02": "Taylor Mobile",
            }
        )
        self.assertEqual(len(set(topic_map.values())), 2)
        client = RecordingClient()
        module.publish_presence_topics(
            client, topic_map, {"00:00:00:00:00:01"}
        )
        self.assertEqual(len(client.messages), 3)
        self.assertTrue(all(options["retain"] for _, _, options in client.messages))
        summary = next(
            payload for topic, payload, _ in client.messages
            if topic == "phonePresence/everyone"
        )
        self.assertEqual(summary, "false")

    def test_midnight_and_night_shutdown_keep_the_same_targets(self):
        expected = [
            ("cmnd/wyzeParkingTree/POWER1", "OFF"),
            ("cmnd/wyzeFrontYard/POWER1", "OFF"),
            ("cmnd/wyzeFrontYard/POWER2", "OFF"),
            ("zigbee2mqtt/BackDoor/set", '{"state": "OFF"}'),
        ]
        for path, function_name in (
            ("Actions/yard_midnight_automation.py", "send_power1_off"),
            ("Actions/yard_presence_night_off.py", "send_outside_lights_off"),
        ):
            module = load_script(path)
            client = RecordingClient()
            with self.subTest(path=path):
                getattr(module, function_name)(client)
                self.assertEqual(
                    [(topic, payload) for topic, payload, _ in client.messages],
                    expected,
                )

    def test_sunrise_turns_off_yard_targets(self):
        module = load_script("Actions/yard_sunrise_automation.py")
        client = RecordingClient()
        module.send_sunrise_off_command(client)
        messages = {topic: payload for topic, payload, _ in client.messages}
        self.assertEqual(
            messages["cmnd/wyzeParkingTree/POWER1"],
            "OFF",
        )
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER1"], "OFF")
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER2"], "OFF")
        self.assertEqual(
            messages["zigbee2mqtt/GardenLights/set"],
            '{"state": "OFF"}',
        )
        self.assertEqual(
            messages["zigbee2mqtt/BackDoor/set"],
            '{"state": "OFF"}',
        )

    def test_sunset_uses_temperature_dependent_backdoor_brightness(self):
        module = load_script("Actions/yard_sunset_automation.py")
        client = RecordingClient()
        with patch.object(module, "_get_outdoor_temperature_f", return_value=50):
            module.send_sunset_on_command(client)
        messages = {topic: payload for topic, payload, _ in client.messages}
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER1"], "ON")
        self.assertEqual(messages["cmnd/wyzeFrontYard/POWER2"], "ON")
        backdoor = next(
            json.loads(payload)
            for topic, payload, _ in client.messages
            if topic == "zigbee2mqtt/BackDoor/set"
        )
        self.assertEqual(backdoor["state"], "ON")
        self.assertEqual(backdoor["brightness"], module.BACKDOOR_COOL_BRIGHTNESS)


class ToolBaselineTests(unittest.TestCase):
    def test_diyhue_monitor_diffs_nested_values_and_redacts_credentials(self):
        module = load_script("Tools/diyhue_monitor.py")
        changes = module.changes(
            {"light": {"name": "old"}},
            {"light": {"name": "new"}, "sensor": {}},
        )
        self.assertEqual(
            changes,
            ['CHANGED /light/name: "old" -> "new"', "ADDED /sensor: {}"],
        )
        self.assertEqual(
            module.redact({"config": {"username": "x", "name": "lamp"}}),
            {"config": {"username": "[REDACTED]", "name": "lamp"}},
        )

    def test_diyhue_registration_saves_only_to_the_supplied_file(self):
        module = load_script("Tools/diyhue_register.py")
        with tempfile.TemporaryDirectory() as directory:
            credentials = Path(directory) / "credentials.py"
            credentials.write_text('MQTT_USER = "test"\n', encoding="utf-8")
            module.save_api_key("test-api-key", credentials)
            saved = credentials.read_text(encoding="utf-8")
            ast.parse(saved)
            self.assertIn("DIYHUE_API_KEY = 'test-api-key'", saved)
            self.assertIn('MQTT_USER = "test"', saved)

    def test_service_classifier_identifies_custom_python_workloads(self):
        module = load_script("Tools/list_automation_services.py")
        properties = {
            "Id": "test.service",
            "FragmentPath": "/etc/systemd/system/test.service",
            "ExecStart": "/usr/bin/python3 /home/automation/Actions/test.py",
            "WorkingDirectory": "/home/automation",
            "ActiveState": "active",
        }
        result = module.classify(properties)
        self.assertEqual(result["python_hint"], "likely")
        self.assertEqual(result["active"], "active")
        self.assertIn("custom workload path", result["reason"])
        self.assertTrue(module.under_prefix("/home/automation", "/home"))

    def test_mqtt_activity_recorder_writes_decodable_jsonl_for_binary_payloads(self):
        module = load_script("Tools/mqtt_activity_logger.py")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.jsonl"
            recorder = module.ActivityRecorder(output)
            try:
                recorder.on_message(
                    None,
                    None,
                    mqtt_message("test/topic", b"\xff"),
                )
            finally:
                recorder.close()
            daily_file = Path(directory) / f"activity.{date.today().isoformat()}.jsonl"
            record = json.loads(daily_file.read_text(encoding="utf-8"))
            self.assertEqual(record["event"], "message")
            self.assertEqual(record["topic"], "test/topic")
            self.assertEqual(record["payload_encoding"], "base64")

    def test_busy_day_counter_counts_only_message_events(self):
        module = load_script("Tools/mqtt_busy_days.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "daily.jsonl"
            path.write_text(
                '{"event":"connected"}\n'
                '{"event":"message","topic":"a"}\n'
                '{"event":"message","topic":"b"}\n',
                encoding="utf-8",
            )
            self.assertEqual(module.message_count(path), 2)


if __name__ == "__main__":
    unittest.main()
