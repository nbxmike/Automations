import contextlib
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from script_test_support import load_script, mqtt_message


class ServiceListTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Tools/build_surveillance_service_list.py")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for directory in ("Actions", "Routers", "Spectres", "Tools"):
            (self.root / directory).mkdir()
        self.config = self.root / "config" / "services.json"

    def pair(self, directory, name, script="", unit=""):
        (self.root / directory / f"{name}.py").write_text(script, encoding="utf-8")
        (self.root / directory / f"{name}.service").write_text(unit, encoding="utf-8")

    def test_scans_pairs_excludes_both_files_and_preserves_enabled_entries(self):
        self.pair("Actions", "action_a")
        self.pair("Routers", "router_b")
        self.pair("Spectres", "excluded_script", "# No_Automation_Surveillance")
        self.pair("Tools", "excluded_unit", unit="# NO_AUTOMATION_SURVEILLANCE")
        (self.root / "Tools" / "unpaired.py").write_text("", encoding="utf-8")
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"services": [
            {"service": "router_b", "role": "router", "enabled": True},
            {"service": "excluded_unit", "role": "tool", "enabled": True},
        ]}), encoding="utf-8")
        output = io.StringIO()
        with patch.object(self.module, "ROOT", self.root), contextlib.redirect_stdout(output):
            self.assertEqual(self.module.main(["--config", str(self.config)]), 0)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), {
            "services": [
                {"service": "router_b", "role": "router", "enabled": True},
                {"service": "action_a", "role": "action", "enabled": False},
            ]
        })
        text = output.getvalue()
        self.assertLess(text.index("action_a - added"), text.index("OMITTED DUE TO"))
        self.assertIn("excluded_script - OMITTED DUE TO no_automation_surveillance KEYWORD", text)
        self.assertIn("excluded_unit - OMITTED DUE TO no_automation_surveillance KEYWORD", text)
        self.assertIn("UNMATCHED:", text)

    def test_errors_leave_existing_file_unchanged(self):
        self.pair("Actions", "same")
        self.pair("Routers", "same")
        self.config.parent.mkdir()
        original = '{"services": []}\n'
        self.config.write_text(original, encoding="utf-8")
        with patch.object(self.module, "ROOT", self.root), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.module.main(["--config", str(self.config)]), 1)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)

    def test_unreadable_directory_does_not_replace_list(self):
        self.config.parent.mkdir()
        original = '{"services": []}\n'
        self.config.write_text(original, encoding="utf-8")
        with patch.object(self.module, "ROOT", self.root), \
                patch.object(Path, "iterdir", side_effect=PermissionError("unreadable")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.module.main(["--config", str(self.config)]), 1)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)


class FakeClient:
    def __init__(self, events):
        self.events = events
        self.messages = []
        self.rc = 0

    def publish(self, topic, payload, **kwargs):
        self.events.append(("publish", topic))
        self.messages.append((topic, payload, kwargs))
        return types.SimpleNamespace(rc=self.rc)

    def subscribe(self, topic, **kwargs):
        return 0, 7


class FakeRecorder:
    def __init__(self, events):
        self.events = events
        self.records = []

    def emit(self, event, **fields):
        self.events.append(("log", event))
        self.records.append((event, fields))


class SurveillanceMonitorTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("Tools/automation_surveillance.py")
        self.actions = []
        self.client = FakeClient(self.actions)
        self.recorder = FakeRecorder(self.actions)
        self.now = 0
        services = [
            {"service": "first", "role": "action", "enabled": True},
            {"service": "second", "role": "router", "enabled": True},
        ]
        self.monitor = self.module.SurveillanceMonitor(
            self.client, services, self.recorder, clock=lambda: self.now
        )
        self.monitor.on_connect(self.client, None, None, 0)
        self.monitor.on_subscribe(self.client, None, 7, [1])
        self.monitor.tick()
        self.first_id = self.monitor.pending["first"]["id"]

    def response(self, request_id, service="first", role="action", **changes):
        data = {
            "protocol_version": 1,
            "response_id": request_id,
            "service": service,
            "role": role,
            "status": "ok",
            "uptime_s": 7,
            "mqtt_connected": True,
            "reported_at": 123,
            "last_success_at": None,
            "error_report": None,
            "error_queue": {"pending": 0, "dropped": 0},
            "details": {},
        }
        data.update(changes)
        return json.dumps(data)

    def send(self, payload, service="first"):
        self.monitor.on_message(
            self.client, None,
            mqtt_message(f"surveillance/v1/response/{service}", payload),
        )

    def test_acknowledges_each_duplicate_before_processing_once(self):
        payload = self.response(self.first_id)
        self.actions.clear()
        self.send(payload)
        self.send(payload)
        self.assertEqual(self.actions[0], ("publish", "surveillance/v1/ack/first"))
        self.assertEqual(sum(event == "response" for event, _ in self.recorder.records), 1)
        acks = [message for message in self.client.messages if message[0].endswith("/ack/first")]
        self.assertEqual(len(acks), 2)
        self.assertEqual(json.loads(acks[0][1])["error_id"], None)
        self.assertEqual(acks[0][2], {"qos": 1, "retain": False})

    def test_no_response_only_on_next_turn_and_old_reply_is_not_processed(self):
        self.now = 20
        self.monitor.tick()
        self.assertNotIn("no_response", [event for event, _ in self.recorder.records])
        self.now = 40
        self.monitor.tick()
        self.assertEqual(
            [fields["service"] for event, fields in self.recorder.records if event == "no_response"],
            ["first"],
        )
        self.send(self.response(self.first_id))
        self.assertFalse(self.monitor.pending["first"]["received"])
        self.assertIn("unknown_response", [event for event, _ in self.recorder.records])
        self.assertTrue(self.client.messages[-1][0].endswith("/ack/first"))

    def test_disconnect_makes_unanswered_check_inconclusive(self):
        self.monitor.on_disconnect(self.client, None, 1)
        self.now = 20
        self.monitor.on_connect(self.client, None, None, 0)
        self.monitor.on_subscribe(self.client, None, 7, [1])
        self.monitor.tick()
        self.now = 40
        self.monitor.tick()
        events = [event for event, _ in self.recorder.records]
        self.assertIn("check_inconclusive", events)
        self.assertNotIn("no_response", events)

    def test_invalid_response_is_not_acknowledged_and_conflicts_are_logged(self):
        before = len(self.client.messages)
        self.send(self.response(self.first_id, error_queue={}))
        self.assertEqual(len(self.client.messages), before)
        self.send(self.response(self.first_id))
        self.send(self.response(self.first_id, details={"state": "ON"}))
        events = [event for event, _ in self.recorder.records]
        self.assertIn("invalid_response", events)
        self.assertIn("conflicting_response", events)
        self.assertEqual(events.count("response"), 1)

    def test_two_id_history_is_independent_for_each_service(self):
        for request_id in ("old1", "old2", "old3"):
            self.send(self.response(request_id))
        self.assertEqual(list(self.monitor.history["first"]), ["old2", "old3"])
        self.assertEqual(len(self.monitor.history["second"]), 0)
        self.send(self.response("old1"))
        events = [event for event, _ in self.recorder.records]
        self.assertEqual(events.count("unknown_response"), 4)

    def test_error_ack_contains_error_id_and_sensitive_fields_are_redacted(self):
        error = {
            "error_id": "err1", "code": "FAIL", "category": "mqtt",
            "message": "connection failed", "occurred_at": 123,
            "context": {"password": "do-not-log"},
        }
        self.send(self.response(
            self.first_id,
            error_report=error,
            error_queue={"pending": 1, "dropped": 2},
        ))
        self.assertEqual(json.loads(self.client.messages[-1][1])["error_id"], "err1")
        report = next(fields["report"] for event, fields in self.recorder.records if event == "response")
        # The real recorder sanitizes before writing; FakeRecorder captures the raw event.
        self.assertEqual(self.module.sanitize(report)["error_report"]["context"]["password"], "[REDACTED]")

    def test_deeply_nested_invalid_json_is_reported_without_ack(self):
        before = len(self.client.messages)
        self.send("[" * 1500 + "]" * 1500)
        self.assertEqual(len(self.client.messages), before)
        self.assertEqual(self.recorder.records[-1][0], "invalid_response")

    def test_failed_publish_does_not_create_pending_check(self):
        self.client.rc = 1
        self.now = 20
        self.monitor.tick()
        self.assertNotIn("second", self.monitor.pending)
        self.assertEqual(self.recorder.records[-1][0], "request_publish_failed")

    def test_failure_and_dropped_counts_are_summarized_periodically(self):
        self.send(self.response(self.first_id, error_queue={"pending": 0, "dropped": 3}))
        self.monitor.failed_services.add("second")
        self.now = 300
        self.monitor.tick()
        summaries = [fields for event, fields in self.recorder.records if event == "health_summary"]
        self.assertEqual(summaries, [{
            "failed_services": ["second"],
            "dropped_errors": {"first": 3},
        }])
        self.monitor.tick()
        self.assertEqual(sum(event == "health_summary" for event, _ in self.recorder.records), 1)

    def test_processing_failure_does_not_prevent_ack_or_reprocess(self):
        payload = self.response(self.first_id)
        with patch.object(self.recorder, "emit", side_effect=OSError("test failure")) as emit:
            with self.assertLogs(level="ERROR"):
                self.send(payload)
            self.send(payload)
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(
            sum(topic.endswith("/ack/first") for topic, _, _ in self.client.messages), 2
        )
        self.assertTrue(self.monitor.pending["first"]["received"])


class DailyLogTests(unittest.TestCase):
    def test_daily_append_retention_and_size_limit(self):
        module = load_script("Tools/automation_surveillance.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = module.DailyLog(root, retention_days=3, max_bytes=1000)
            log.write({"event": "old"}, date(2026, 12, 1))
            log.write({"event": "first"}, date(2026, 12, 14))
            log.write({"event": "second"}, date(2026, 12, 14))
            self.assertFalse((root / "automation_surveillance-2026-12-01.jsonl").exists())
            current = root / "automation_surveillance-2026-12-14.jsonl"
            self.assertEqual(len(current.read_text(encoding="utf-8").splitlines()), 2)
            log.max_bytes = current.stat().st_size
            with self.assertRaises(OSError):
                log.write({"event": "over-limit"}, date(2026, 12, 14))
            self.assertTrue(current.exists())


if __name__ == "__main__":
    unittest.main()
