#!/usr/bin/env python3
"""Build the surveillance service list from matching Python and systemd files."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
ROLES = {
    "Actions": "action",
    "Routers": "router",
    "Spectres": "spectre",
    "Tools": "tool",
}
EXCLUSION_MARKER = "no_automation_surveillance"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
DEFAULT_CONFIG = Path.home() / ".config" / "automation_surveillance" / "services.json"


def validate_service_list(data, require_enabled=False):
    if not isinstance(data, dict) or not isinstance(data.get("services"), list):
        raise ValueError("service list must be an object containing a services array")
    services = data["services"]
    names = set()
    for entry in services:
        if not isinstance(entry, dict):
            raise ValueError("each service must be an object")
        name = entry.get("service")
        role = entry.get("role")
        enabled = entry.get("enabled")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid service name: {name!r}")
        if name in names:
            raise ValueError(f"duplicate service name: {name}")
        if role not in ROLES.values():
            raise ValueError(f"invalid role for {name}: {role!r}")
        if not isinstance(enabled, bool):
            raise ValueError(f"enabled must be a boolean for {name}")
        names.add(name)
    if require_enabled and not any(entry["enabled"] for entry in services):
        raise ValueError("service list has no enabled services")
    return services


def scan_services(root):
    discovered = {}
    excluded = []
    unmatched = []
    paired_names = set()
    for directory, role in ROLES.items():
        folder = root / directory
        if not folder.is_dir():
            raise ValueError(f"service directory not found: {folder}")
        entries = list(folder.iterdir())
        python_files = {path.stem: path for path in entries if path.suffix == ".py" and path.is_file()}
        unit_files = {path.stem: path for path in entries if path.suffix == ".service" and path.is_file()}
        for name in sorted(python_files.keys() ^ unit_files.keys()):
            unmatched.append(python_files.get(name) or unit_files[name])
        for name in sorted(python_files.keys() & unit_files.keys()):
            if not NAME_PATTERN.fullmatch(name):
                raise ValueError(f"invalid service filename: {name}")
            if name in paired_names:
                raise ValueError(f"duplicate service name across directories: {name}")
            paired_names.add(name)
            script = python_files[name]
            unit = unit_files[name]
            script_text = script.read_text(encoding="utf-8")
            unit_text = unit.read_text(encoding="utf-8")
            if EXCLUSION_MARKER in script_text.lower() or EXCLUSION_MARKER in unit_text.lower():
                excluded.append(name)
            else:
                discovered[name] = role
    return discovered, excluded, unmatched


def update_services(existing, discovered):
    result = []
    remaining = dict(discovered)
    for entry in existing:
        name = entry["service"]
        if name in remaining:
            result.append({
                "service": name,
                "role": remaining.pop(name),
                "enabled": entry["enabled"],
            })
    for name in sorted(remaining):
        result.append({"service": name, "role": remaining[name], "enabled": False})
    return result


def write_list(path, services):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            json.dump({"services": services}, output, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG,
        help="service list path (default: ~/.config/automation_surveillance/services.json)",
    )
    args = parser.parse_args(argv)
    path = args.config.expanduser()
    try:
        discovered, excluded, unmatched = scan_services(ROOT)
        if path.exists():
            with path.open(encoding="utf-8") as source:
                existing = validate_service_list(json.load(source))
        else:
            existing = []
        services = update_services(existing, discovered)
        previous = {entry["service"] for entry in existing}
        for entry in services:
            label = "retained" if entry["service"] in previous else "added"
            print(f"{entry['service']} - {label} ({entry['role']})")
        print("\nOMITTED DUE TO no_automation_surveillance KEYWORD:")
        for name in excluded:
            print(f"{name} - OMITTED DUE TO no_automation_surveillance KEYWORD")
        if not excluded:
            print("none")
        for item in unmatched:
            print(f"UNMATCHED: {item}")
        removed = previous - set(discovered)
        for name in sorted(removed):
            print(f"{name} - removed from list")
        write_list(path, services)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        print(f"Service list was not saved: {error}", file=sys.stderr)
        return 1
    print(f"Saved {len(services)} services to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
