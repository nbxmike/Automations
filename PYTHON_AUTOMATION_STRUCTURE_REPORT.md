# Python Automation Structure Review

## Scope

Reviewed the 28 Python scripts in [Actions/](./Actions/), [Routers/](./Routers/), and [Spectres/). The separate `Tools/` and `tests/` directories are outside this role-based comparison.

## Shared patterns

- Most scripts use Paho MQTT callback API v2, load broker credentials from `automation_credentials.py`, set MQTT credentials and reconnect delays, and define a guarded entry point.
- `Actions` and `Routers` generally build a host-based client ID with a per-script suffix. `Spectres` instead use a host and `DEVICE_NAME`.
- The virtual-light interface is largely Tasmota-compatible (`cmnd/` and `stat/` topics) and includes Home Assistant MQTT discovery. Physical-device routing also uses Zigbee2MQTT (`zigbee2mqtt/.../set`) where needed.
- No ESPHome-specific conventions were found in these directories.

## Actions

All nine Actions now use `async main()` and Paho's `loop_start()`/`loop_stop()` lifecycle. The asyncio loop owns scheduled work; blocking controller or weather calls are delegated to worker threads where needed.

- [presence_check_v2.py](./Actions/presence_check_v2.py) now uses an async polling loop, awaits between polls, and runs its synchronous Omada `urllib` call with `asyncio.to_thread()`.
- [omada_presence_automation.py](./Actions/omada_presence_automation.py) offloads synchronous Omada requests and uses async sleeps instead of blocking the event loop.
- [yard_sunset_automation.py](./Actions/yard_sunset_automation.py) runs the weather-dependent sunset action in a worker thread while still waiting for its result before choosing the BackDoor brightness.
- The other six Actions already followed the async/Paho background-loop lifecycle.

### Device/API conventions

- The three kitchen actions ([default_color_temp.py](./Actions/default_color_temp.py), [kitchen_dimming.py](./Actions/kitchen_dimming.py), and [kitchen_early_morning_on.py](./Actions/kitchen_early_morning_on.py)) combine Zigbee2MQTT topics with Tasmota `cmnd/.../Backlog0` commands for the CCT strip.
- The yard scripts use Tasmota command topics for outlet/light control; some also listen to Zigbee2MQTT or virtual-device state topics.
- [omada_presence_automation.py](./Actions/omada_presence_automation.py) is the other Omada-integrated action, but it follows the asynchronous action lifecycle and uses the `requests` library.
- Explicit OS signal handlers are present in [yard_midnight_automation.py](./Actions/yard_midnight_automation.py) and [yard_presence_night_off.py](./Actions/yard_presence_night_off.py), but not consistently across the other Actions.

## Routers

All seven Routers now use a synchronous `main()` with Paho `loop_forever()`, attach the same MQTT callbacks, and disconnect in `finally`. The basement and kitchen routers were changed from an async sleep loop with `loop_start()` to this direct Paho lifecycle.

The virtual-light command interface and hardware mappings remain route-specific:

The physical-device conventions differ by route:

- [backyard_spectre_router.py](./Routers/backyard_spectre_router.py) and [kitchen_spectre_router.py](./Routers/kitchen_spectre_router.py) translate virtual commands to both Zigbee2MQTT and Tasmota-compatible commands.
- [basement_spectre_router.py](./Routers/basement_spectre_router.py) maps the virtual light to a Zigbee2MQTT light.
- [christmasTree_spectre_router.py](./Routers/christmasTree_spectre_router.py) maps the on/off virtual light to the Zigbee2MQTT device `ikea3_0d1b`.
- [frontyard_spectre_router.py](./Routers/frontyard_spectre_router.py) and [bugZapper_spectre_router.py](./Routers/bugZapper_spectre_router.py) map virtual commands to Tasmota outlet power commands.
- [outdoor_spectre_router.py](./Routers/outdoor_spectre_router.py) is a virtual-topic relay between yard lights rather than a direct Tasmota or Zigbee2MQTT device adapter.

## Spectres

The Spectres share a synchronous `main()`/`loop_forever()` lifecycle, MQTT connection callbacks, and a common state/discovery setup. Nine scripts form the feature-rich template: [backGardenSpectre.py](./Spectres/backGardenSpectre.py), [BackyardSpecter.py](./Spectres/BackyardSpecter.py), [basementSpectre.py](./Spectres/basementSpectre.py), [diningRoomSpectre.py](./Spectres/diningRoomSpectre.py), [frontyardSpectre.py](./Spectres/frontyardSpectre.py), [kitchenSpecter.py](./Spectres/kitchenSpecter.py), [livingRoomSpectre.py](./Spectres/livingRoomSpectre.py), [masterBedroomSpecter.py](./Spectres/masterBedroomSpecter.py), and [outdoorSpecter.py](./Spectres/outdoorSpecter.py). They include brightness/color-temperature and manual-trigger handling.

Differences within this group:

- [arrivalOverride.py](./Spectres/arrivalOverride.py), [bugZapperSpectre.py](./Spectres/bugZapperSpectre.py), and [christmasTreeSpectre.py](./Spectres/christmasTreeSpectre.py) are reduced power-only variants; they omit the brightness/color-temperature and manual-trigger handling used by the feature-rich group.
- [kitchenSpecter.py](./Spectres/kitchenSpecter.py) adds a separate `_set_power()` helper to the feature-rich structure.
- Spectre filenames vary between camelCase and PascalCase, and between the spellings `Spectre` and `Specter` (for example, `backGardenSpectre.py` versus `BackyardSpecter.py`).

All scripts in Actions, Routers, and Spectres now derive the repository root from `__file__` and add it to `sys.path` before importing `automation_credentials`. The Tools that read credentials use an explicit root-relative file path instead.

## Suggested standardization targets

1. **Done:** Actions use the async/Paho background-loop pattern; Routers and Spectres use synchronous `loop_forever()`.
2. Standardize client-ID construction. The root-relative credentials import bootstrap is consistent across Actions, Routers, and Spectres.
3. Keep hardware-specific topic translation in routers, but document Tasmota and Zigbee2MQTT adapters separately; do not treat their topic conventions as interchangeable.
4. Choose one filename casing and the `Spectre` spelling for future files. Preserve current names unless renaming is coordinated with service/config references.
5. Keep the power-only Spectres as intentional capability variants.
