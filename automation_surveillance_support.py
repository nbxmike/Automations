"""Shared in-memory MQTT surveillance transport for automation services."""

from collections import deque
import asyncio
import json
import logging
import threading
import time
import uuid


class Surveillance:
    MAX_PAYLOAD_BYTES = 65536
    RETRY_SECONDS = 20
    GIVE_UP_SECONDS = 600
    MAX_EVENTS = 64

    def __init__(self, service, role, clock=None, wall_clock=None):
        self.service = service
        self.role = role
        self.REQUEST_TOPIC = f"surveillance/v1/request/{service}"
        self.RESPONSE_TOPIC = f"surveillance/v1/response/{service}"
        self.ACK_TOPIC = f"surveillance/v1/ack/{service}"
        self.clock = clock or time.monotonic
        self.wall_clock = wall_clock or time.time
        self.started = self.clock()
        self.lock = threading.RLock()
        self.events = deque()
        self.dropped = 0
        self.connected = False
        self.ever_connected = False
        self.outage = False
        self.stopping = False
        self.ready = False
        self.subscription_mids = set()
        self.subscription_failed = False
        self.subscription_round_failed = False
        self.command_failed = False
        self.task_failed = False
        self.last_success_at = None
        self.details = {}
        self.conditions = set()
        self.outstanding = None
        self.recent_requests = deque(maxlen=2)

    def _event(self, code, category, message):
        logging.info("Surveillance event: %s", code)
        if len(self.events) >= self.MAX_EVENTS:
            self.dropped += 1
            logging.error("Surveillance event queue full; dropped %s", code)
            return
        self.events.append({
            "error_id": uuid.uuid4().hex.upper(),
            "code": code,
            "category": category,
            "message": message,
            "occurred_at": int(self.wall_clock()),
            "context": {},
        })

    def connection_failed(self):
        with self.lock:
            if not self.stopping and not self.connected and not self.outage:
                self.outage = True
                self._event("MQTT_CONNECT_FAILED", "mqtt", "MQTT connection failed")

    def connection_succeeded(self):
        with self.lock:
            if self.ever_connected and self.outage:
                self._event("MQTT_RECONNECTED", "mqtt", "MQTT connection restored")
            self.connected = True
            self.ever_connected = True
            self.outage = False
            self.ready = False
            self.subscription_mids.clear()
            self.subscription_round_failed = False

    def disconnected(self, unexpected):
        with self.lock:
            if unexpected and self.connected and not self.stopping:
                self.outage = True
                self._event("MQTT_DISCONNECTED", "mqtt", "MQTT disconnected unexpectedly")
            self.connected = False
            self.ready = False
            self.subscription_mids.clear()

    def subscribe(self, client, topic, qos=0):
        with self.lock:
            result, mid = client.subscribe(topic, qos=qos)
            if result != 0:
                logging.error("Unable to subscribe to MQTT topic %s", topic)
                self._subscription_failure()
                return False
            self.subscription_mids.add(mid)
            return True

    def _subscription_failure(self):
        self.ready = False
        self.subscription_round_failed = True
        if not self.subscription_failed:
            self.subscription_failed = True
            self._event("MQTT_SUBSCRIBE_FAILED", "mqtt", "MQTT subscription failed")

    def subscribed(self, mid, reason_codes):
        with self.lock:
            if mid not in self.subscription_mids:
                return
            self.subscription_mids.remove(mid)
            codes = [getattr(reason, "value", reason) for reason in reason_codes]
            if not codes or any(code >= 128 for code in codes):
                logging.error("Broker rejected an MQTT subscription")
                self._subscription_failure()
                return
            if not self.subscription_mids and not self.subscription_round_failed:
                if self.subscription_failed:
                    self._event("MQTT_SUBSCRIBE_RECOVERED", "mqtt", "MQTT subscriptions restored")
                self.subscription_failed = False
                self.ready = True

    def command_result(self, success):
        with self.lock:
            if not success and not self.command_failed:
                self.command_failed = True
                self._event("MQTT_PUBLISH_FAILED", "mqtt", "MQTT publish failed")
            elif success and self.command_failed:
                self.command_failed = False
                self._event("MQTT_PUBLISH_RECOVERED", "mqtt", "MQTT publish recovered")

    def task_result(self, success):
        with self.lock:
            if not success and not self.task_failed:
                self.task_failed = True
                self._event("AUTOMATION_TASK_FAILED", "automation", "Automation timer task failed")
            elif success and self.task_failed:
                self.task_failed = False
                self._event("AUTOMATION_TASK_RECOVERED", "automation", "Automation timer task recovered")

    def condition(self, name, failed, failure_code, recovery_code, message, category="automation"):
        with self.lock:
            if failed and name not in self.conditions:
                self.conditions.add(name)
                self._event(failure_code, category, message + " unavailable")
            elif not failed and name in self.conditions:
                self.conditions.remove(name)
                self._event(recovery_code, category, message + " restored")

    def record_success(self, **details):
        with self.lock:
            self.last_success_at = int(self.wall_clock())
            self.details.update(details)

    def record_command(self):
        with self.lock:
            self.last_success_at = int(self.wall_clock())
            self.details["accepted_commands"] = self.details.get("accepted_commands", 0) + 1

    def _expire(self, now):
        if self.outstanding and now - self.outstanding["started"] >= self.GIVE_UP_SECONDS:
            self.outstanding = None
            self._event("RESPONSE_ACK_TIMEOUT", "surveillance", "Surveillance response was not acknowledged")

    def _publish(self, client):
        try:
            result = client.publish(
                self.RESPONSE_TOPIC, self.outstanding["payload"], qos=1, retain=False
            )
        except (OSError, RuntimeError, ValueError):
            logging.error("Unable to publish surveillance response")
            return
        if result.rc != 0:
            logging.warning("Unable to publish surveillance response (rc=%s)", result.rc)

    def tick(self, client):
        with self.lock:
            now = self.clock()
            self._expire(now)
            if self.outstanding and now >= self.outstanding["next_retry"]:
                if self.connected:
                    self._publish(client)
                self.outstanding["next_retry"] = now + self.RETRY_SECONDS

    def message(self, client, msg):
        if getattr(msg, "retain", False) or len(msg.payload) > self.MAX_PAYLOAD_BYTES:
            logging.warning("Rejected retained or oversized surveillance message")
            return
        try:
            def reject_constant(value):
                raise ValueError("invalid JSON number")
            data = json.loads(msg.payload.decode("utf-8"), parse_constant=reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            logging.warning("Rejected invalid surveillance JSON")
            return
        if not isinstance(data, dict) or type(data.get("protocol_version")) is not int \
                or data["protocol_version"] != 1:
            logging.warning("Rejected invalid surveillance envelope")
            return
        with self.lock:
            now = self.clock()
            self._expire(now)
            if msg.topic == self.ACK_TOPIC:
                if "response_id" not in data or "error_id" not in data or not self.outstanding:
                    return
                response = self.outstanding
                if (type(data["response_id"]) is not type(response["id"])
                        or data["response_id"] != response["id"]
                        or data["error_id"] != response["error_id"]):
                    return
                if response["error_id"] is not None:
                    if not self.events or self.events[0]["error_id"] != response["error_id"]:
                        logging.error("Surveillance event queue does not match acknowledged response")
                        return
                    self.events.popleft()
                self.outstanding = None
                return
            if msg.topic != self.REQUEST_TOPIC or "request_id" not in data:
                return
            request_id = data["request_id"]
            if any(type(request_id) is type(previous) and request_id == previous
                   for previous in self.recent_requests):
                return
            error = self.events[0] if self.events else None
            response = {
                "protocol_version": 1,
                "response_id": request_id,
                "service": self.service,
                "role": self.role,
                "status": "ok" if self.ready else "startup",
                "uptime_s": max(0, int(now - self.started)),
                "mqtt_connected": self.connected,
                "reported_at": int(self.wall_clock()),
                "last_success_at": self.last_success_at,
                "error_report": error,
                "error_queue": {"pending": len(self.events), "dropped": self.dropped},
                "details": dict(self.details),
            }
            try:
                payload = json.dumps(response, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                logging.warning("Unable to serialize surveillance request ID")
                return
            self.recent_requests.append(request_id)
            self.outstanding = {
                "id": request_id,
                "error_id": error["error_id"] if error else None,
                "payload": payload,
                "started": now,
                "next_retry": now + self.RETRY_SECONDS,
            }
            self._publish(client)


def publish_observed(client, topic, payload, surveillance, **kwargs):
    try:
        result = client.publish(topic, payload, **kwargs)
    except (OSError, RuntimeError):
        surveillance.command_result(False)
        raise
    surveillance.command_result(result.rc == 0)
    if result.rc != 0:
        logging.error("MQTT publish failed (rc=%s)", result.rc)
    return result


class SpectreSurveillance(Surveillance):
    def __init__(self, service, state_snapshot, clock=None, wall_clock=None):
        super().__init__(service, "spectre", clock, wall_clock)
        self.state_snapshot = state_snapshot
        self.details = {
            **state_snapshot(),
            "received_commands": 0,
            "last_command_at": None,
            "last_command_kind": None,
            "discovery_accepted": None,
            "successful_state_publications": 0,
        }

    def update_state(self):
        with self.lock:
            self.details.update(self.state_snapshot())

    def command_received(self, kind):
        with self.lock:
            self.details["received_commands"] += 1
            self.details["last_command_at"] = int(self.wall_clock())
            self.details["last_command_kind"] = kind

    def state_published(self):
        with self.lock:
            self.last_success_at = int(self.wall_clock())
            self.details["successful_state_publications"] += 1

    def publish_discovery(self, client, topic, payload):
        with self.lock:
            try:
                result = publish_observed(client, topic, payload, self, retain=True)
            except (OSError, RuntimeError):
                self.details["discovery_accepted"] = False
                raise
            self.details["discovery_accepted"] = result.rc == 0
            return result


class RouterSurveillance(Surveillance):
    def __init__(self, service, clock=None, wall_clock=None):
        super().__init__(service, "router", clock, wall_clock)
        self.details = {
            "received_commands": 0,
            "last_command_at": None,
            "last_command_kind": None,
            "accepted_forwards": 0,
            "failed_forwards": 0,
            "last_forward_at": None,
            "last_forward_target": None,
            "last_forward_accepted": None,
        }

    def command_received(self, kind):
        with self.lock:
            self.details["received_commands"] += 1
            self.details["last_command_at"] = int(self.wall_clock())
            self.details["last_command_kind"] = kind

    def forward_result(self, topic, accepted):
        with self.lock:
            now = int(self.wall_clock())
            self.details["last_forward_at"] = now
            self.details["last_forward_target"] = topic
            self.details["last_forward_accepted"] = accepted
            key = "accepted_forwards" if accepted else "failed_forwards"
            self.details[key] += 1
            if accepted:
                self.last_success_at = now

    def publish_forward(self, client, topic, payload, **kwargs):
        with self.lock:
            try:
                result = publish_observed(client, topic, payload, self, **kwargs)
            except (OSError, RuntimeError):
                self.forward_result(topic, False)
                raise
            self.forward_result(topic, result.rc == 0)
            return result


def start_sync_surveillance(client, surveillance):
    original_connect = client.on_connect
    original_disconnect = client.on_disconnect
    original_message = client.on_message

    def on_connect(c, userdata, flags, reason, properties=None):
        if reason == 0:
            surveillance.connection_succeeded()
        else:
            surveillance.connection_failed()
        original_connect(c, userdata, flags, reason, properties)
        if reason == 0:
            surveillance.subscribe(c, surveillance.REQUEST_TOPIC, qos=1)
            surveillance.subscribe(c, surveillance.ACK_TOPIC, qos=1)

    def on_disconnect(c, userdata, flags, reason, properties=None):
        surveillance.disconnected(reason != 0)
        original_disconnect(c, userdata, flags, reason, properties)

    def on_message(c, userdata, message):
        if message.topic in (surveillance.REQUEST_TOPIC, surveillance.ACK_TOPIC):
            surveillance.message(c, message)
        else:
            original_message(c, userdata, message)

    def on_subscribe(c, userdata, mid, reasons, properties=None):
        surveillance.subscribed(mid, reasons)

    def on_connect_fail(c, userdata):
        surveillance.connection_failed()
        logging.warning("MQTT connection failed; retrying.")

    stop_retries = threading.Event()

    def retry_responses():
        while not stop_retries.wait(1):
            surveillance.tick(client)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.on_subscribe = on_subscribe
    client.on_connect_fail = on_connect_fail
    retry_thread = threading.Thread(target=retry_responses, name="surveillance-retry")
    retry_thread.start()
    return stop_retries, retry_thread


def stop_sync_surveillance(surveillance, retry_state):
    with surveillance.lock:
        surveillance.stopping = True
    stop_retries, retry_thread = retry_state
    stop_retries.set()
    retry_thread.join()


start_router_surveillance = start_sync_surveillance
stop_router_surveillance = stop_sync_surveillance


def publish_work(client, topic, payload, surveillance, **kwargs):
    result = publish_observed(client, topic, payload, surveillance, **kwargs)
    if result.rc == 0:
        surveillance.record_command()
    return result


def start_surveillance(client, surveillance):
    original_connect = getattr(client, "on_connect", None)
    original_disconnect = getattr(client, "on_disconnect", None)
    original_message = getattr(client, "on_message", None)

    def on_connect(c, userdata, flags, reason, properties=None):
        if reason == 0:
            surveillance.connection_succeeded()
        else:
            surveillance.connection_failed()
        if original_connect:
            original_connect(c, userdata, flags, reason, properties)
        if reason == 0:
            surveillance.subscribe(c, surveillance.REQUEST_TOPIC, qos=1)
            surveillance.subscribe(c, surveillance.ACK_TOPIC, qos=1)

    def on_disconnect(c, userdata, flags, reason, properties=None):
        surveillance.disconnected(reason != 0)
        if original_disconnect:
            original_disconnect(c, userdata, flags, reason, properties)

    def on_message(c, userdata, message):
        if message.topic in (surveillance.REQUEST_TOPIC, surveillance.ACK_TOPIC):
            surveillance.message(c, message)
        elif original_message:
            original_message(c, userdata, message)

    def on_subscribe(c, userdata, mid, reasons, properties=None):
        surveillance.subscribed(mid, reasons)

    def on_connect_fail(c, userdata):
        surveillance.connection_failed()
        logging.warning("MQTT connection failed; retrying.")

    async def retry():
        while True:
            await asyncio.sleep(1)
            surveillance.tick(client)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.on_subscribe = on_subscribe
    client.on_connect_fail = on_connect_fail
    return asyncio.create_task(retry())


async def stop_surveillance(surveillance, task):
    with surveillance.lock:
        surveillance.stopping = True
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
