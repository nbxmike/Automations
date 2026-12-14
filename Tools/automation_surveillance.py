#!/usr/bin/env python3
"""Poll configured automation services and record their MQTT health reports."""
# no_automation_surveillance
import argparse
from collections import OrderedDict
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import runpy
import signal
import socket
import sys
import threading
import time
import uuid

from build_surveillance_service_list import DEFAULT_CONFIG, validate_service_list


ROOT = Path(__file__).resolve().parents[1]
TOPIC_PREFIX = "surveillance/v1"
MAX_PAYLOAD_BYTES = 65536
SUMMARY_INTERVAL = 300
LOG_PREFIX = "automation_surveillance-"
LOG_SUFFIX = ".jsonl"
SENSITIVE_KEY = re.compile(
    r"password|passwd|secret|credential|token|api.?key|client.?key|"
    r"username|mac.?address|ip.?address|phone|ssid",
    re.IGNORECASE,
)
SENSITIVE_TEXT = re.compile(
    r"(password|passwd|secret|token|api.?key|client.?key)\s*[:=]\s*\S+",
    re.IGNORECASE,
)


def sanitize(value, depth=0):
    if depth >= 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {
            str(key)[:128]: "[REDACTED]" if SENSITIVE_KEY.search(str(key))
            else sanitize(item, depth + 1)
            for key, item in list(value.items())[:50]
        }
    if isinstance(value, list):
        return [sanitize(item, depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return SENSITIVE_TEXT.sub(r"\1=[REDACTED]", value[:256])
    return value


class DailyLog:
    def __init__(self, directory, retention_days, max_bytes):
        self.directory = directory
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        directory.mkdir(parents=True, exist_ok=True)

    def write(self, record, local_date=None):
        today = local_date or datetime.now().astimezone().date()
        active = self.directory / f"{LOG_PREFIX}{today.isoformat()}{LOG_SUFFIX}"
        payload = (json.dumps(record, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
        files = []
        cutoff = today - timedelta(days=self.retention_days - 1)
        for path in self.directory.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            name = path.name
            if not name.startswith(LOG_PREFIX) or not name.endswith(LOG_SUFFIX):
                continue
            date_text = name[len(LOG_PREFIX):-len(LOG_SUFFIX)]
            try:
                file_date = date.fromisoformat(date_text)
            except ValueError:
                continue
            if date_text != file_date.isoformat():
                continue
            if file_date < cutoff and path != active:
                path.unlink()
            else:
                files.append((file_date, path, path.stat().st_size))
        if active.is_symlink():
            raise OSError("active surveillance log must not be a symbolic link")
        total = sum(size for _, _, size in files)
        for _, path, size in sorted(files):
            if total + len(payload) <= self.max_bytes:
                break
            if path != active:
                path.unlink()
                total -= size
        if total + len(payload) > self.max_bytes:
            raise OSError("surveillance daily log size limit reached")
        with active.open("ab") as output:
            output.write(payload)


class EventRecorder:
    def __init__(self, daily_log):
        self.daily_log = daily_log
        self.events = queue.Queue(maxsize=2048)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="surveillance-log", daemon=True)

    def start(self):
        self.thread.start()

    def emit(self, event, **fields):
        record = {"event": event, "timestamp": int(time.time()), **sanitize(fields)}
        try:
            self.events.put_nowait(record)
        except queue.Full:
            logging.error("Surveillance log queue is full; event %s could not be recorded", event)

    def _run(self):
        while True:
            try:
                record = self.events.get(timeout=0.2)
            except queue.Empty:
                if self.stopping.is_set():
                    return
                continue
            try:
                while True:
                    try:
                        self.daily_log.write(record)
                        break
                    except (OSError, UnicodeError, ValueError) as error:
                        logging.error("Unable to write surveillance log: %s", error)
                        if self.stopping.wait(5):
                            logging.error("Surveillance log event could not be saved before shutdown")
                            return
            finally:
                self.events.task_done()

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive() or not self.events.empty():
            logging.error("Surveillance logger stopped with unwritten events")


def _integer(value):
    return type(value) is int and value >= 0


def _short_string(value):
    return isinstance(value, str) and 0 < len(value) <= 256


def validate_response(payload, service, role):
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("response exceeds size limit")

    def reject_constant(value):
        raise ValueError(f"invalid JSON number: {value}")

    try:
        data = json.loads(payload.decode("utf-8"), parse_constant=reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ValueError("invalid JSON response") from error
    if not isinstance(data, dict):
        raise ValueError("response must be an object")
    if type(data.get("protocol_version")) is not int or data["protocol_version"] != 1:
        raise ValueError("unsupported protocol version")
    if data.get("service") != service or data.get("role") != role:
        raise ValueError("response identity or role does not match the configured service")
    if not _short_string(data.get("response_id")):
        raise ValueError("invalid response ID")
    if data.get("status") not in ("startup", "ok"):
        raise ValueError("invalid status")
    if not _integer(data.get("uptime_s")) or not isinstance(data.get("mqtt_connected"), bool):
        raise ValueError("invalid uptime or MQTT state")
    if not _integer(data.get("reported_at")):
        raise ValueError("invalid reported_at")
    if "last_success_at" not in data or (
        data["last_success_at"] is not None and not _integer(data["last_success_at"])
    ):
        raise ValueError("invalid last_success_at")
    counts = data.get("error_queue")
    if not isinstance(counts, dict) or not all(
        _integer(counts.get(key)) for key in ("pending", "dropped")
    ):
        raise ValueError("invalid error_queue")
    if "error_report" not in data:
        raise ValueError("missing error_report")
    error = data["error_report"]
    if error is not None:
        if not isinstance(error, dict) or not all(
            _short_string(error.get(key)) for key in ("error_id", "code", "category", "message")
        ):
            raise ValueError("invalid error report")
        if not _integer(error.get("occurred_at")) or not isinstance(error.get("context"), dict):
            raise ValueError("invalid error report timestamp or context")
    if not isinstance(data.get("details"), dict):
        raise ValueError("details must be an object")
    return data


class SurveillanceMonitor:
    def __init__(self, client, services, recorder, interval=20, clock=time.monotonic):
        self.client = client
        self.services = [entry for entry in services if entry["enabled"]]
        self.roles = {entry["service"]: entry["role"] for entry in self.services}
        self.recorder = recorder
        self.interval = interval
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}
        self.history = {name: OrderedDict() for name in self.roles}
        self.failed_services = set()
        self.dropped_counts = {}
        self.next_summary = self.clock() + SUMMARY_INTERVAL
        self.index = 0
        self.next_due = None
        self.ready = False
        self.subscription_mid = None

    def on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            self.recorder.emit("broker_connection_failed", reason=str(reason_code))
            logging.error("MQTT connection rejected: %s", reason_code)
            return
        result, mid = client.subscribe(f"{TOPIC_PREFIX}/response/+", qos=1)
        if result != 0:
            self.recorder.emit("subscription_failed", result=result)
            logging.error("Unable to subscribe to surveillance responses: %s", result)
            return
        with self.lock:
            self.subscription_mid = mid
        self.recorder.emit("broker_connected")

    def on_subscribe(self, client, userdata, mid, reason_codes, properties=None):
        codes = [getattr(reason, "value", reason) for reason in reason_codes]
        if not codes or any(code >= 128 for code in codes):
            self.recorder.emit("subscription_rejected", mid=mid)
            logging.error("Broker rejected the surveillance response subscription")
            return
        with self.lock:
            if mid != self.subscription_mid:
                return
            self.ready = True
            self.next_due = self.clock()
        self.recorder.emit("subscribed")

    def on_disconnect(self, client, userdata, flags, reason_code=None, properties=None):
        if reason_code is None:
            reason_code = flags
        with self.lock:
            self.ready = False
            self.subscription_mid = None
            self.next_due = None
            for pending in self.pending.values():
                if not pending["received"]:
                    pending["inconclusive"] = True
        self.recorder.emit("broker_disconnected", reason=str(reason_code))
        if reason_code != 0:
            logging.warning("MQTT disconnected: %s", reason_code)

    def on_connect_fail(self, client, userdata):
        self.recorder.emit("broker_connection_failed")
        logging.warning("MQTT connection failed; retrying")

    def tick(self):
        with self.lock:
            now = self.clock()
            if now >= self.next_summary:
                dropped = {name: count for name, count in self.dropped_counts.items() if count}
                if self.failed_services or dropped:
                    self.recorder.emit(
                        "health_summary",
                        failed_services=sorted(self.failed_services),
                        dropped_errors=dropped,
                    )
                self.next_summary = now + SUMMARY_INTERVAL
            if not self.ready or self.next_due is None or now < self.next_due:
                return
            service = self.services[self.index]["service"]
            self.index = (self.index + 1) % len(self.services)
            self.next_due = now + self.interval
            previous = self.pending.pop(service, None)
            if previous and not previous["received"]:
                event = "check_inconclusive" if previous["inconclusive"] else "no_response"
                if not previous["inconclusive"]:
                    self.failed_services.add(service)
                self.recorder.emit(event, service=service, request_id=previous["id"])
            request_id = uuid.uuid4().hex.upper()
            request = json.dumps({"request_id": request_id, "protocol_version": 1})
            self.pending[service] = {
                "id": request_id, "received": False, "inconclusive": False,
            }
            result = self.client.publish(
                f"{TOPIC_PREFIX}/request/{service}", request, qos=1, retain=False
            )
            if result.rc != 0:
                self.pending.pop(service, None)
                self.recorder.emit("request_publish_failed", service=service, result=result.rc)
                logging.error("Unable to publish surveillance request for %s: %s", service, result.rc)
                return
            self.recorder.emit("request_sent", service=service, request_id=request_id)

    def on_message(self, client, userdata, message):
        prefix = f"{TOPIC_PREFIX}/response/"
        if not message.topic.startswith(prefix):
            self.recorder.emit("unknown_message", topic=message.topic[:256])
            return
        service = message.topic[len(prefix):]
        role = self.roles.get(service)
        if role is None:
            self.recorder.emit("unknown_message", topic=message.topic[:256])
            return
        payload = bytes(message.payload)
        try:
            data = validate_response(payload, service, role)
        except ValueError as error:
            self.recorder.emit("invalid_response", service=service, reason=str(error))
            return
        request_id = data["response_id"]
        error = data["error_report"]
        ack = json.dumps({
            "protocol_version": 1,
            "response_id": request_id,
            "error_id": None if error is None else error["error_id"],
        })
        result = client.publish(f"{TOPIC_PREFIX}/ack/{service}", ack, qos=1, retain=False)
        if result.rc != 0:
            self.recorder.emit("ack_publish_failed", service=service, result=result.rc)
            logging.error("Unable to acknowledge surveillance response from %s: %s", service, result.rc)
        fingerprint = hashlib.sha256(payload).hexdigest()
        with self.lock:
            history = self.history[service]
            old_fingerprint = history.get(request_id)
            if old_fingerprint is not None:
                if old_fingerprint != fingerprint:
                    self.recorder.emit("conflicting_response", service=service, request_id=request_id)
                return
            history[request_id] = fingerprint
            if len(history) > 2:
                history.popitem(last=False)
            pending = self.pending.get(service)
            if pending is None or pending["id"] != request_id:
                self.recorder.emit("unknown_response", service=service, request_id=request_id)
                return
            if pending["received"]:
                self.recorder.emit("conflicting_response", service=service, request_id=request_id)
                return
            pending["received"] = True
            self.dropped_counts[service] = data["error_queue"]["dropped"]
            try:
                self.recorder.emit("response", service=service, request_id=request_id, report=data)
                if service in self.failed_services:
                    self.failed_services.remove(service)
                    self.recorder.emit("service_recovered", service=service, request_id=request_id)
            except (OSError, UnicodeError, ValueError) as error:
                logging.error("Unable to process surveillance response from %s: %s", service, error)


def positive_int(value):
    try:
        result = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if result <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--interval", type=int, choices=range(15, 31), default=20, metavar="15-30")
    parser.add_argument("--log-dir", type=Path, default=Path("/var/log/automation-surveillance"))
    parser.add_argument("--retention-days", type=positive_int, default=30)
    parser.add_argument("--max-log-mib", type=positive_int, default=150)
    return parser.parse_args(argv)


def load_credentials():
    credentials = runpy.run_path(str(ROOT / "automation_credentials.py"))
    return tuple(credentials[name] for name in ("MQTT_BROKER", "MQTT_PORT", "MQTT_USER", "MQTT_PASS"))


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        with args.config.expanduser().open(encoding="utf-8") as source:
            services = validate_service_list(json.load(source), require_enabled=True)
        broker, port, username, password = load_credentials()
        daily_log = DailyLog(args.log_dir.expanduser(), args.retention_days, args.max_log_mib * 1024 * 1024)
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, ValueError, SyntaxError) as error:
        logging.error("Unable to start automation surveillance: %s", error)
        return 1

    from paho.mqtt import client as mqtt_client

    client_id = f"{socket.gethostname()}_AutomationSurveillance_{uuid.uuid4().hex[:8]}"
    options = {"client_id": client_id, "clean_session": True}
    if hasattr(mqtt_client, "CallbackAPIVersion"):
        options["callback_api_version"] = mqtt_client.CallbackAPIVersion.VERSION2
    client = mqtt_client.Client(**options)
    client.username_pw_set(username, password)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    recorder = EventRecorder(daily_log)
    monitor = SurveillanceMonitor(client, services, recorder, interval=args.interval)
    client.on_connect = monitor.on_connect
    client.on_subscribe = monitor.on_subscribe
    client.on_disconnect = monitor.on_disconnect
    client.on_connect_fail = monitor.on_connect_fail
    client.on_message = monitor.on_message
    stopping = threading.Event()

    def stop(signum, frame):
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    recorder.start()
    recorder.emit("started", services=len(monitor.services))
    try:
        client.connect_async(broker, port, keepalive=60)
        client.loop_start()
        while not stopping.wait(0.25):
            monitor.tick()
    finally:
        client.disconnect()
        client.loop_stop()
        recorder.emit("stopped")
        recorder.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
