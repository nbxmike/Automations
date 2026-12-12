# Python Automation Structure Review

## Scope

Reviewed the 26 Python scripts in [Actions/](./Actions/), [Routers/](./Routers/), and [Spectres/](./Spectres/). The separate `Tools/` and `tests/` directories are outside this role-based comparison.

## Shared patterns

- Most scripts use Paho MQTT callback API v2, load broker credentials from `automation_credentials.py`, set MQTT credentials and reconnect delays, and define a guarded entry point.
- `Actions` and `Routers` generally build a host-based client ID with a per-script suffix. `Spectres` instead use a host and `DEVICE_NAME`.
- The virtual-light interface is largely Tasmota-compatible (`cmnd/` and `stat/` topics) and includes Home Assistant MQTT discovery. Physical-device routing also uses Zigbee2MQTT (`zigbee2mqtt/.../set`) where needed.
- No ESPHome-specific conventions were found in these directories.

## Actions

### Main structural outlier

Eight scripts use an `async main()` and run the MQTT network loop with `loop_start()`/`loop_stop()`:

- [default_color_temp.py](./Actions/default_color_temp.py)
- [kitchen_dimming.py](./Actions/kitchen_dimming.py)
- [kitchen_early_morning_on.py](./Actions/kitchen_early_morning_on.py)
- [omada_presence_automation.py](./Actions/omada_presence_automation.py)
- [yard_midnight_automation.py](./Actions/yard_midnight_automation.py)
- [yard_presence_night_off.py](./Actions/yard_presence_night_off.py)
- [yard_sunrise_automation.py](./Actions/yard_sunrise_automation.py)
- [yard_sunset_automation.py](./Actions/yard_sunset_automation.py)

[presence_check_v2.py](./Actions/presence_check_v2.py) is notably different: it has a synchronous, blocking polling loop, a custom Omada API class using `urllib`, and `print`-based output rather than the logging setup used by the others. It creates its MQTT client in a separate helper and does not use the shared `generate_client_id()` pattern.

### Device/API conventions

- The three kitchen actions ([default_color_temp.py](./Actions/default_color_temp.py), [kitchen_dimming.py](./Actions/kitchen_dimming.py), and [kitchen_early_morning_on.py](./Actions/kitchen_early_morning_on.py)) combine Zigbee2MQTT topics with Tasmota `cmnd/.../Backlog0` commands for the CCT strip.
- The yard scripts use Tasmota command topics for outlet/light control; some also listen to Zigbee2MQTT or virtual-device state topics.
- [omada_presence_automation.py](./Actions/omada_presence_automation.py) is the other Omada-integrated action, but it follows the asynchronous action lifecycle and uses the `requests` library.
- Explicit OS signal handlers are present in [yard_midnight_automation.py](./Actions/yard_midnight_automation.py) and [yard_presence_night_off.py](./Actions/yard_presence_night_off.py), but not consistently across the other Actions.

## Routers

All six routers use the common virtual-light command interface and MQTT callbacks, but their client-loop lifecycle splits into two styles:

- Synchronous `main()` with `loop_forever()`: [backyard_spectre_router.py](./Routers/backyard_spectre_router.py), [bugZapper_spectre_router.py](./Routers/bugZapper_spectre_router.py), [frontyard_spectre_router.py](./Routers/frontyard_spectre_router.py), and [outdoor_spectre_router.py](./Routers/outdoor_spectre_router.py).
- `async main()` with `loop_start()`/`loop_stop()`: [basement_spectre_router.py](./Routers/basement_spectre_router.py) and [kitchen_spectre_router.py](./Routers/kitchen_spectre_router.py).

The physical-device conventions differ by route:

- [backyard_spectre_router.py](./Routers/backyard_spectre_router.py) and [kitchen_spectre_router.py](./Routers/kitchen_spectre_router.py) translate virtual commands to both Zigbee2MQTT and Tasmota-compatible commands.
- [basement_spectre_router.py](./Routers/basement_spectre_router.py) maps the virtual light to a Zigbee2MQTT light.
- [frontyard_spectre_router.py](./Routers/frontyard_spectre_router.py) and [bugZapper_spectre_router.py](./Routers/bugZapper_spectre_router.py) map virtual commands to Tasmota outlet power commands.
- [outdoor_spectre_router.py](./Routers/outdoor_spectre_router.py) is a virtual-topic relay between yard lights rather than a direct Tasmota or Zigbee2MQTT device adapter.

## Spectres

Eight scripts form a consistent feature-rich group: [backGardenSpectre.py](./Spectres/backGardenSpectre.py), [BackyardSpecter.py](./Spectres/BackyardSpecter.py), [basementSpectre.py](./Spectres/basementSpectre.py), [diningRoomSpectre.py](./Spectres/diningRoomSpectre.py), [frontyardSpectre.py](./Spectres/frontyardSpectre.py), [livingRoomSpectre.py](./Spectres/livingRoomSpectre.py), [masterBedroomSpecter.py](./Spectres/masterBedroomSpecter.py), and [outdoorSpecter.py](./Spectres/outdoorSpecter.py). They share the same overall state, discovery, command-handler, signal-shutdown, and `loop_forever()` structure, including brightness/color-temperature and manual-trigger handling.

Differences within this group:

- [kitchenSpecter.py](./Spectres/kitchenSpecter.py) follows the feature-rich structure but adds a separate `_set_power()` helper.
- [arrivalOverride.py](./Spectres/arrivalOverride.py) and [bugZapperSpectre.py](./Spectres/bugZapperSpectre.py) are reduced power-only variants; they omit the brightness/color-temperature and manual-trigger handling used by the feature-rich group.
- Spectre filenames vary between camelCase and PascalCase, and between the spellings `Spectre` and `Specter` (for example, `backGardenSpectre.py` versus `BackyardSpecter.py`).

All scripts in Actions, Routers, and Spectres now derive the repository root from `__file__` and add it to `sys.path` before importing `automation_credentials`. The Tools that read credentials use an explicit root-relative file path instead.

## Suggested standardization targets

1. Pick one MQTT lifecycle pattern per role and use it consistently; document any intentional async exception.
2. Standardize client-ID construction. The root-relative credentials import bootstrap is now consistent across Actions, Routers, and Spectres.
3. Keep hardware-specific topic translation in routers, but document the Tasmota and Zigbee2MQTT adapters separately; do not treat their topic conventions as interchangeable.
4. Choose one filename casing and the `Spectre` spelling for future files. Preserve current names unless renaming is coordinated with service/config references.
5. Keep the two reduced Spectres and the synchronous Omada poller as intentional variants, or align them with the relevant role template if their behavior later expands.
