import importlib.util
from pathlib import Path
import sys
import types
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIRECTORIES = ("Actions", "Routers", "Spectres", "Tools")


def production_scripts():
    return [
        path
        for directory in SCRIPT_DIRECTORIES
        for path in sorted((ROOT / directory).glob("*.py"))
    ]


def load_script(path):
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    module_name = f"baseline_{path.parent.name.lower()}_{path.stem}"

    credentials = types.ModuleType("automation_credentials")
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
    for key, value in credential_values.items():
        setattr(credentials, key, value)

    paho = types.ModuleType("paho")
    mqtt = types.ModuleType("paho.mqtt")
    mqtt_client = types.ModuleType("paho.mqtt.client")
    mqtt_client.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    mqtt_client.MQTT_ERR_SUCCESS = 0
    mqtt.client = mqtt_client

    requests = types.ModuleType("requests")
    requests.Session = object
    modules = {
        "automation_credentials": credentials,
        "paho": paho,
        "paho.mqtt": mqtt,
        "paho.mqtt.client": mqtt_client,
        "requests": requests,
    }
    module_spec = importlib.util.spec_from_file_location(module_name, path)
    if module_spec is None or module_spec.loader is None:
        raise ImportError(f"Cannot load test module from {path}")
    module = importlib.util.module_from_spec(module_spec)
    tools_path = str(ROOT / "Tools")

    with patch.dict(sys.modules, modules), patch.object(
        sys, "path", [tools_path, *sys.path]
    ):
        sys.modules[module_name] = module
        try:
            module_spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)

    return module


class RecordingClient:
    def __init__(self):
        self.messages = []
        self.subscriptions = []

    def publish(self, topic, payload, **kwargs):
        self.messages.append((topic, payload, kwargs))
        return types.SimpleNamespace(rc=0)

    def subscribe(self, topic, *args, **kwargs):
        self.subscriptions.append((topic, args, kwargs))
        return 0, len(self.subscriptions)


def mqtt_message(topic, payload):
    if isinstance(payload, str):
        payload = payload.encode()
    return types.SimpleNamespace(topic=topic, payload=payload, qos=1, retain=False, dup=False, mid=1)
