# Home Automations

**Run `sudo ./install_dependencies.sh` before you install any services.** The services won't start until the Python packages and system tools it installs are present.

These scripts run on a Raspberry Pi as systemd services from `/home/pi/automations`. They talk to the MQTT broker (Zigbee2MQTT and Tasmota) to automate kitchen and yard lights, the Wyze plugs (`wyzeParkingTree` and `wyzeFrontYard`), and the late-arrival override.

Copy the whole repository, preserving [Actions/](Actions/), [Spectres/](Spectres/),
[Routers/](Routers/), and [Tools/](Tools/). Script and service names are
case-sensitive on the Pi; MQTT topic names are also case-sensitive.

## Quick start

Run these on the Pi:

```sh
# 1. Copy the repository to /home/pi/automations, preserving its subdirectories,
#    then fix the root shell scripts' line endings and permissions.
#    (needed when the files were edited on Windows). No sudo needed; you own these files.
cd /home/pi/automations
sed -i 's/\r$//' *.sh
chmod +x *.sh

# 2. Install dependencies. REQUIRED FIRST. Needs sudo.
sudo ./install_dependencies.sh

# 3. Normalize files in all supported folders and check the listed scripts.
#    No sudo needed. The installer also runs this check.
./check_python_syntax.sh

# 4. Before installing surveillance, enable at least one instrumented service
#    in its generated list; see "Automation surveillance" below.
python3 Tools/build_surveillance_service_list.py

# 5. Install, enable and start the services. Needs sudo.
sudo ./install_services.sh --all
```

## Automation surveillance

The monitor infrastructure is installed separately from instrumentation of
individual services. A service marked `no_automation_surveillance` is omitted
from the list until surveillance support is added and the marker is removed.
The generator scans matching Python/service file pairs in `Actions/`, `Routers/`,
`Spectres/`, and `Tools/`, prints included and excluded services, and updates
`~/.config/automation_surveillance/services.json` for the user running it.

Run the generator as `pi`, review that file, and change `enabled` to `true`
for at least one deployed service that implements the surveillance protocol:

```sh
python3 Tools/build_surveillance_service_list.py
# Edit /home/pi/.config/automation_surveillance/services.json.
sudo ./install_services.sh automation_surveillance
systemctl status automation_surveillance.service
journalctl -u automation_surveillance.service -f
```

Newly discovered entries are disabled. Re-running the generator preserves
eligible entries' selections; restart the monitor after editing the list with
`sudo ./reinstall_services.sh automation_surveillance`. If running the generator
from a root shell, use `sudo -u pi python3 Tools/build_surveillance_service_list.py`
so the file is written for the service user. The monitor fails clearly if no
service is enabled. Prepare the list before `--all`, which also starts the
monitor.

The service uses `User=pi` and systemd's `LogsDirectory` to create
`/var/log/automation-surveillance/`. Logs are JSON Lines in one file per local
day; the defaults are 30 days and 150 MiB total. A receipt acknowledgment does
not guarantee the response was logged. See
[SERVICE_SURVEILLANCE_REQUIREMENTS.txt](SERVICE_SURVEILLANCE_REQUIREMENTS.txt)
for the protocol and its limitations.

`kitchen_dimming` supports surveillance. Its `last_success_at` is the time
it last decoded a recognized kitchen light-state update, and `details` counts
such updates since startup; neither proves a dimming command reached a device.
Its readiness requires acknowledgment of its MQTT subscriptions. To monitor
it, deploy/restart the updated service, regenerate the list as `pi`, enable
its entry, and restart `automation_surveillance`.

`default_color_temp` reports `successful_default_cycles` and the last
cycle's `last_brightness` and `last_color_temp` in `details`. A successful
cycle completed its default evaluation with every attempted MQTT publish
accepted locally; values are null when not yet known or skipped because a
manual setting was supplied. These are commanded defaults, not device
confirmations. `last_success_at` is the time of that cycle. Missing solar
configuration and its observed recovery are also queued as events.

All Action services import `automation_surveillance_support.py` from the
repository root. Copy that file to `/home/pi/automations` before deploying or
restarting updated scripts. They retry initial broker failures instead of
terminating immediately. Enable the desired generated list entries and
restart the monitor to include them. `omada_presence_automation` remains
excluded from the installer and must be explicitly deployed separately if
needed; its controller login also retries after an initial failure.

The early-morning and yard Actions report `accepted_commands` and the time
of the latest locally accepted automation publish; this is not physical-device
confirmation. Sunrise/sunset Actions also report the most recently calculated
time and trigger flag; the early-morning Action reports its last calculated
sunrise. Missing or uncomputable solar information generates an event. The
sunset Action also reports weather retrieval failures and recoveries.
The two Omada Actions report `successful_polls` and the last successful
controller-poll time, plus controller failure/recovery events; surveillance
does not include individual presence, phone names, or device identifiers.

All Routers also import the shared support file. Their `details` report received
command count, most recent command time and kind, accepted and failed forwarding
counts, and the most recent forwarding time, target and local acceptance result.
`last_success_at` is the latest locally accepted forward. A command count
includes invalid commands on a recognized topic; accepted forwards do not
confirm device delivery. The outdoor router forwards to virtual yard routers,
not directly to devices. Routers retry initial broker failures. Deploy the
updated helper and routers, restart the routers, regenerate the list as `pi`,
enable desired entries, and restart the monitor.

All Spectres report their virtual ON/OFF state; dimmable Spectres also report
brightness and color temperature. Their details include received-command count,
most recent command time and kind, the most recent discovery publish's local
acceptance, and the number of complete state publications accepted locally.
`last_success_at` is the latest such state publication, including the initial
publication on connection. A publication counts only if all state messages
are accepted locally: four for dimmable Spectres and three for on/off Spectres.
Received commands include invalid commands on a recognized topic. These are
virtual settings, not physical-device confirmations. Spectres retry initial
broker failures. Deploy the updated helper and Spectres, restart the services,
regenerate the list as `pi`, enable desired entries, and restart the monitor.

## Offline regression tests

Run the Python regression suite before and after changing automation scripts:

```sh
python3 -m unittest discover -s tests -v
```

The suite checks syntax and import/entry-point coverage for every production
script, along with baseline MQTT routing, state publication, and tool behavior.
MQTT, controller, and device interactions are mocked; passing tests do not
replace a live-service and hardware smoke test. These are behavioral regression
tests, not latency or throughput benchmarks.

## Local credentials

Each automation script now reads its broker and controller credentials from a local file named `automation_credentials.py`. That file is git-ignored, so the real username/password values are kept off the remote repository.

Create `automation_credentials.py` in `/home/pi/automations` beside the support scripts and fill in your local values before running anything:

```python
MQTT_BROKER = "www.xxx.yyy.zzz"
MQTT_PORT = 1883
MQTT_USER = "your_mqtt_user"
MQTT_PASS = "your_mqtt_password"

OMADA_BASE_URL = "https://your-omada-host:8043"
OMADA_CLIENT_ID = "your_omada_client_id"
OMADA_CLIENT_SECRET = "your_omada_client_secret"
OMADA_SITE_ID = "your_site_id"
OMADA_USERNAME = "your_omada_user"
OMADA_PASSWORD = "your_omada_password"
```

## Automations

| Python script | Service file | What it does |
|---|---|---|
| `Actions/kitchen_early_morning_on.py` | `Actions/kitchen_early_morning_on.service` | Kitchen presence or FoyerStairMotion between 05:00 and sunrise turns on off/unknown kitchen strips and the Girier dimmer, outlet 1 of the backyard plug, GardenLights, gardenPath, and BackDoor. Kitchen strips use brightness 127 and 500 mireds; BackDoor uses brightness 50. Already-on devices are left unchanged. |
| `Actions/kitchen_dimming.py` | `Actions/kitchen_dimming.service` | After 5 minutes of vacancy, dims eligible kitchen lights to brightness 38 (about 15%) and strips to 500 mireds. After 90 seconds of continuous occupancy, raises eligible lights below brightness 204 (about 80%), unless manual brightness intervention suppresses recovery. No daylight restriction applies. |
| `Actions/default_color_temp.py` | `Actions/default_color_temp.service` | Waits 5 seconds after manual kitchen ON, then applies brightness 200 and daylight/nighttime color temperature 300/500 mireds if those values were not manually supplied. Cancels if the virtual light turns off. |
| `Routers/kitchen_spectre_router.py` | `Routers/kitchen_spectre_router.service` | Routes `kitchenGhostly` commands to the Fridge and Sink Zigbee strips, KitchenCombinedStrip Tasmota strip, and Girier dimmer. Scales virtual color temperature 153-454 to 153-500 for all strips. |
| `Routers/backyard_spectre_router.py` | `Routers/backyard_spectre_router.service` | Routes `backyardGhostly` ON/brightness/color-temp commands to both backyard plug outlets, GardenLights, gardenPath, and BackDoor. OFF only applies to `wyzeParkingTree/POWER1`; all other devices remain unchanged. |
| `Routers/frontyard_spectre_router.py` | `Routers/frontyard_spectre_router.service` | Listens for `frontyardGhostly` virtual-device commands and switches both outlets (`POWER1` and `POWER2`) of the `wyzeFrontYard` Tasmota Wyze Plug Outdoor. ON and OFF control both outlets; brightness and color-temp commands are treated as ON because the plug cannot dim. |
| `Routers/bugZapper_spectre_router.py` | `Routers/bugZapper_spectre_router.service` | Listens for `bugZapperGhostly` virtual-device ON/OFF commands and switches outlet 2 (`cmnd/wyzeParkingTree/POWER2`) of the Wyze plug. Outlet 1 is not affected. |
| `Routers/christmasTree_spectre_router.py` | `Routers/christmasTree_spectre_router.service` | Routes `christmasTreeGhostly` ON/OFF commands to the `ikea3_0d1b` Zigbee2MQTT device. |
| `Routers/outdoor_spectre_router.py` | `Routers/outdoor_spectre_router.service` | Forwards `outdoorGhostly` commands to `backyardGhostly` and `frontyardGhostly`, without controlling hardware directly or changing yard behavior. |
| `Routers/basement_spectre_router.py` | `Routers/basement_spectre_router.service` | Listens for `basementGhostly` virtual-device commands and forwards state, brightness, and color temperature to the `Basement_Oil_Tank_Light` Zigbee2MQTT light. |
| `Actions/yard_sunset_automation.py` | `Actions/yard_sunset_automation.service` | Turns on both outlets of the Tasmota Wyze Plug Outdoor, GardenLights, and gardenPath at sunset. BackDoor uses 50% brightness at or below 60 F, otherwise 25%. |
| `Actions/yard_midnight_automation.py` | `Actions/yard_midnight_automation.service` | Turns off outlet 1 of the Wyze plug and turns off the BackDoor Zigbee light at midnight, unless the late-arrival override is ON. An override older than 6 hours is treated as stale and ignored. |
| `Actions/yard_sunrise_automation.py` | `Actions/yard_sunrise_automation.service` | Turns off both outlets of the Wyze plug at sunrise and turns off GardenLights, gardenPath, and the BackDoor Zigbee light. |
| `Actions/yard_presence_night_off.py` | `Actions/yard_presence_night_off.service` | Between 21:00 and sunrise, when `phonePresence/everyone` has stayed true for 10 minutes and the arrival override is OFF, turns off outside lights. If Wyze/BackDoor turns back ON, the timer restarts. |
| `Actions/presence_check_v2.py` | `Actions/presence_check_v2.service` | Polls the Omada OpenAPI client list and publishes retained boolean MQTT topics under `phonePresence/` for each tracked person plus `phonePresence/everyone` (logical AND). |
| `Actions/omada_presence_automation.py` | `Actions/omada_presence_automation.service` | Legacy automation, excluded from scripted install/reinstall and syntax-check registration. Checks the Omada controller client list and turns off backyard outlet 1 when every expected phone is home. |

### Kitchen MQTT topics and scaling

All four kitchen scripts keep the existing Fridge and Sink strips and also
control `KitchenCombinedStrip`; the new strip does not replace either old one.

| Device | Command topic | State topics used by kitchen automations |
|---|---|---|
| Fridge strip | `zigbee2mqtt/Fridge LED Strip/set` | `zigbee2mqtt/Fridge LED Strip` |
| Sink strip | `zigbee2mqtt/Sink LED Strip/set` | `zigbee2mqtt/Sink LED Strip` |
| Girier dimmer | `girier01/11/set` | `girier01/11/get` |
| Combined CCT strip | `cmnd/KitchenCombinedStrip/Backlog0` | `stat/KitchenCombinedStrip/RESULT`, `tele/KitchenCombinedStrip/STATE` |

The dimming and early-morning scripts request the combined strip's state with
an empty payload on `cmnd/KitchenCombinedStrip/STATE`. They parse `POWER` or
`POWER1`; dimming also reads `Dimmer` and converts it to the internal 0-254 scale.
The early-morning script also queries the Zigbee strips on their `/get` topics.
If occupancy is already known when an ON light first reports its state or
reports a brightness below the recovery target, the dimming service starts
the recovery timer if one is not already active, unless manual brightness
intervention has suppressed recovery. This also handles a strip reboot while
the room remains occupied. Explicit brightness and color temperature in a
combined virtual-light ON command suppress their respective post-ON defaults.

Brightness uses the 0-254 scale for Zigbee/Girier and converts to Tasmota's
0-100 `Dimmer` scale. Nonzero values convert to at least 1:

| Internal brightness | Tasmota Dimmer |
|---|---|
| 38 (vacancy dim) | 15 |
| 127 (early morning) | 50 |
| 200 (manual-ON default) | 79 |
| 204 (occupancy recovery) | 80 |

The kitchen router stretches the virtual device's 153-454 mired range onto
153-500 for all strips: 153 stays 153, 300 becomes 322, and 454 becomes 500.
The backyard router uses the same scaling for GardenLights and BackDoor.
Fixed values in Actions scripts are already physical mired values and are not
stretched. Tasmota `CT` is limited to 153-500.

Kitchen dimming and default application use Zigbee `transition: 3` and
one-shot Tasmota `Fade2 1; Speed2 6` prefixes for an approximate 3-second fade.
The kitchen router uses transition 0 and `Fade2 0`; early morning does not
override fade settings. One-shot commands leave saved Tasmota fade settings
unchanged and require firmware supporting `Fade2`, `Speed2`, and `Backlog0`.
Tasmota `Dimmer`/`CT` commands normally turn the light on; unlike an explicit
power command, that behavior depends on device configuration (including
`SetOption20`).

### Sunset BackDoor Temperature Rule

`yard_sunset_automation.py` requests approximate current outdoor air temperature
from [Open-Meteo](https://open-meteo.com/en/docs) using its existing latitude and
longitude. This is weather-model data, not a sensor measurement at the house.
The free endpoint needs no API key for personal/non-commercial use. The Pi needs
outbound HTTPS access, valid CA certificates, and an accurate system clock.
Coordinates are sent to the weather provider. No additional Python packages are
required.

When the sunset action runs, a temperature at or below 60 F sets BackDoor to
brightness `127` (50% of Zigbee2MQTT's 254 maximum); warmer weather uses `64`
(approximately 25%). The lookup has a 10-second socket timeout. Missing, invalid,
or more than one-hour-old readings fall back to 25%, with a warning in the
service journal. Other lights retain their existing behavior. Temperature is
checked only for the sunset action, not continuously throughout the night.

### Android Wi-Fi MAC setting for `Hornburg`

Android can use a randomized MAC address for each Wi-Fi network. To use the phone's device MAC only on the home network `Hornburg`:

1. Open **Settings** and go to **Network & internet** > **Internet** (on some phones, **Connections** > **Wi-Fi**).
2. Tap the settings/gear icon next to `Hornburg` to open that network's details.
3. Open **Privacy** or **MAC address type** and select **Use device MAC** or **Phone MAC** instead of **Randomized MAC**.
4. Reconnect to `Hornburg` if prompted.
5. Check the connected phone's MAC address in Omada. `presence_check_v2.py` matches phones using the addresses in `TARGET_MACS`; if the address there differs, update that phone's entry to the address Omada reports.

Menu names vary between Android versions and manufacturers. This setting is per Wi-Fi network; changing it for `Hornburg` does not disable randomized MAC addresses on other networks. Using the device MAC makes it consistently identifiable on this network, but also exposes that hardware address to the network.

### Virtual devices and services

The repository defines the following virtual devices. This inventory does not
imply every service has been deployed or enabled on the Pi.

| Virtual name | Script | Service name | Control |
|---|---|---|---|
| `arrivalOverride` | [Spectres/arrivalOverride.py](Spectres/arrivalOverride.py) | `arrivalOverride` | On/off override consumed by yard midnight and presence automations. |
| `christmasTreeGhostly` | [Spectres/christmasTreeSpectre.py](Spectres/christmasTreeSpectre.py) | `christmasTreeSpectre` | Christmas tree light; on/off only, routed to Zigbee2MQTT device `ikea3_0d1b`. |
| `kitchenGhostly` | [Spectres/kitchenSpecter.py](Spectres/kitchenSpecter.py) | `kitchenSpecter` | Kitchen router; brightness and color temperature. |
| `backyardGhostly` | [Spectres/BackyardSpecter.py](Spectres/BackyardSpecter.py) | `BackyardSpecter` | Backyard router; brightness and color temperature. |
| `frontyardGhostly` | [Spectres/frontyardSpectre.py](Spectres/frontyardSpectre.py) | `frontyardSpectre` | Front-yard router. Exports brightness/color temperature for future dimmable hardware; the current plug only switches. |
| `bugZapperGhostly` | [Spectres/bugZapperSpectre.py](Spectres/bugZapperSpectre.py) | `bugZapperSpectre` | Bug-zapper router; on/off only, following the existing arrivalOverride bridge pattern. |
| `outdoorGhostly` | [Spectres/outdoorSpecter.py](Spectres/outdoorSpecter.py) | `outdoorSpecter` | Outdoor router forwards to both yard virtual devices. |
| `basementGhostly` | [Spectres/basementSpectre.py](Spectres/basementSpectre.py) | `basementSpectre` | Basement router; brightness and color temperature. |
| `backGardenGhostly` | [Spectres/backGardenSpectre.py](Spectres/backGardenSpectre.py) | `backGardenSpectre` | Virtual state only; no dedicated router. |
| `diningRoomGhostly` | [Spectres/diningRoomSpectre.py](Spectres/diningRoomSpectre.py) | `diningRoomSpectre` | Virtual state only; no dedicated router. |
| `livingRoomGhostly` | [Spectres/livingRoomSpectre.py](Spectres/livingRoomSpectre.py) | `livingRoomSpectre` | Virtual state only; no dedicated router. |
| `masterBedroomGhostly` | [Spectres/masterBedroomSpecter.py](Spectres/masterBedroomSpecter.py) | `masterBedroomSpecter` | Virtual state only; no dedicated router. |

Each virtual service has a matching `.service` file beside its Python script.
Virtual devices publish Home Assistant discovery for bridge integration.
Adding/enabling a service does not establish that Alexa/diyHue has discovered it.

### Virtual MQTT topic contract

Replace `<name>` with the exact virtual name from the table above.

| Purpose | Topic | Payload |
|---|---|---|
| Power command | `cmnd/<name>/POWER`, `cmnd/<name>/SET` | `ON` / `OFF` (boolean-like text also accepted). |
| JSON command | `lights/<name>/set` | `{"state":"ON"}`; dimmable devices also accept `brightness`, `color_temp`, or nested `color.temp`. |
| Power state | `stat/<name>/POWER` | Retained `ON` / `OFF`. |
| JSON state | `lights/<name>/state` | Retained JSON. |
| Discovery | `homeassistant/light/<name>/light/config` | Retained discovery JSON. |
| Brightness command (dimmable only) | `cmnd/<name>/brightness`, `cmnd/<name>/brightnessWithOnOff` | Numeric 1-254; clamped to this range. |
| Color-temperature command (dimmable only) | `cmnd/<name>/colorTemp`, `cmnd/<name>/colorTempWithOnOff` | Numeric 153-454 mireds; clamped to this range. |
| Brightness state (dimmable only) | `stat/<name>/brightness` | Retained numeric text. |
| Color-temperature state (dimmable only) | `stat/<name>/colorTemp` | Retained numeric text. |
| Manual markers (dimmable only) | `stat/<name>/manuallyTriggeredPower`, `stat/<name>/manuallyTriggeredBrightness`, `stat/<name>/manuallyTriggeredColorTemp` | Retained `ON` for 5 seconds, then `OFF`. |

`WithOnOff` commands set the virtual light ON as well as updating its level.
`arrivalOverride`, `bugZapperGhostly`, and `christmasTreeGhostly` are on/off only: they do not publish
brightness, color-temperature, or manual-marker topics, and also publish
retained JSON on `stat/<name>/STATE`. Virtual services initialize their power
state to OFF on connection; these states are not physical-device acknowledgments.
Do not retain command publications, to avoid replaying old actions on reconnect.

For example, front-yard commands are
`cmnd/frontyardGhostly/POWER`, `cmnd/frontyardGhostly/SET`,
`cmnd/frontyardGhostly/brightness`,
`cmnd/frontyardGhostly/brightnessWithOnOff`,
`cmnd/frontyardGhostly/colorTemp`,
`cmnd/frontyardGhostly/colorTempWithOnOff`, and
`lights/frontyardGhostly/set`. Its retained state topics are
`stat/frontyardGhostly/POWER`, `stat/frontyardGhostly/brightness`,
`stat/frontyardGhostly/colorTemp`, and `lights/frontyardGhostly/state`.

### Yard routing and installation

| Router service | Virtual input | Physical commands |
|---|---|---|
| `backyard_spectre_router` | `backyardGhostly` | ON/level commands switch `cmnd/wyzeParkingTree/POWER1` and `POWER2` ON and send ON to `zigbee2mqtt/GardenLights/set`, `zigbee2mqtt/gardenPath/set`, and `zigbee2mqtt/BackDoor/set`. Brightness/color temperature apply to GardenLights and BackDoor only. OFF switches only `cmnd/wyzeParkingTree/POWER1` OFF. |
| `frontyard_spectre_router` | `frontyardGhostly` | ON/OFF switch both `cmnd/wyzeFrontYard/POWER1` and `cmnd/wyzeFrontYard/POWER2`. Brightness/color-temperature commands mean ON; an explicit JSON state takes precedence. |
| `bugZapper_spectre_router` | `bugZapperGhostly` | ON/OFF switch only `cmnd/wyzeParkingTree/POWER2`. |
| `outdoor_spectre_router` | `outdoorGhostly` | No physical topics; forwards to matching `backyardGhostly` and `frontyardGhostly` command topics. |

The outdoor router forwards `lights/outdoorGhostly/set` JSON commands and
`cmnd/outdoorGhostly/POWER`, `SET`, `brightness`, `brightnessWithOnOff`,
`colorTemp`, and `colorTempWithOnOff` to the matching command topics for both
yards. Each payload is forwarded unchanged and non-retained, once per yard.
The yard routers perform any brightness/color-temperature conversions.
State and manual-trigger topics are not forwarded, preventing feedback loops.
Forwarded commands update the yard virtual devices and their manual-trigger
flags just like direct Alexa commands.

Outdoor OFF retains the existing backyard behavior: only
`wyzeParkingTree/POWER1` turns off; POWER2, GardenLights, gardenPath, and BackDoor
are left unchanged. Both `wyzeFrontYard` outlets turn off. Outdoor virtual state
is not aggregated from physical or yard state.

Install the outdoor router with `sudo ./install_services.sh outdoor_spectre_router`
(also discovered by `--all`). The existing `outdoorSpecter`, `BackyardSpecter`,
`frontyardSpectre`, `backyard_spectre_router`, and `frontyard_spectre_router`
services should be running for virtual state updates and physical control.
No installer/reinstaller changes are needed because they discover services
in `Routers/` automatically.

Install the bug-zapper virtual device and router on the Pi with:

```sh
sudo ./install_services.sh bugZapperSpectre
sudo ./install_services.sh bugZapper_spectre_router
```

Install the front-yard virtual device and router with:

```sh
sudo ./install_services.sh frontyardSpectre
sudo ./install_services.sh frontyard_spectre_router
```

All these services are also discovered by `--all`. The bug-zapper router does not
take exclusive control of `wyzeParkingTree/POWER2`: the existing backyard router
and sunset automation can still turn it on, and the sunrise automation can
turn it off. Those behaviors are unchanged. Its virtual state represents the
last virtual command, not feedback from the physical outlet.

### Kitchen Alexa manual intervention

Use `kitchenGhostly` as the Alexa kitchen light. Its brightness commands publish
`ON` briefly to `stat/kitchenGhostly/manuallyTriggeredBrightness`.
`Actions/kitchen_dimming.py` uses this marker to suppress auto-brightening until
vacancy clears the manual cycle. `Actions/default_color_temp.py` uses the power,
brightness, and color-temperature markers to decide which manual-ON defaults
to apply.

MQTT topics for `kitchenGhostly`:

- Power command/state: `cmnd/kitchenGhostly/POWER` and `stat/kitchenGhostly/POWER`
- Brightness commands: `cmnd/kitchenGhostly/brightness` and `cmnd/kitchenGhostly/brightnessWithOnOff`
- Current brightness: `stat/kitchenGhostly/brightness`
- Manual-intervention flags: `stat/kitchenGhostly/manuallyTriggeredPower`, `stat/kitchenGhostly/manuallyTriggeredBrightness`, `stat/kitchenGhostly/manuallyTriggeredColorTemp`

## Support scripts

### `install_dependencies.sh` (sudo required)

```sh
sudo ./install_dependencies.sh
```

Installs everything the automations need. It uses APT packages (`python3`, `python3-paho-mqtt`, `python3-requests`, `python3-astral`) and is safe to run again. It exits with an error if it isn't run with `sudo`.

The Roku router additionally requires the Roku TV ECP endpoint to be reachable
on the automation host (normally TCP port 8060). Set `ROKUTV_IP` in the root
`automation_credentials.py`. Install and start its unit with:

```sh
sudo ./install_services.sh opus_roku_router
sudo ./install_services.sh teesmart_roku_router
```

The units publish MQTT discovery at
`homeassistant/light/roku_livingroom_hdmi1/light/config` for HA/diyHue-style
MQTT discovery and
`homeassistant/light/teesmart_roku_hdmi2/light/config`. Opus activates HDMI 1;
TeeSmart activates HDMI 2. Both require the Roku IP and MQTT broker settings in
`automation_credentials.py`.

The paired Roku router `.py`/`.service` files are discovered by
`Tools/build_surveillance_service_list.py`. Rebuild the surveillance service
list after installing or removing services:

```sh
python3 Tools/build_surveillance_service_list.py
```

Enable `opus_roku_router` and `teesmart_roku_router` in the resulting
`~/.config/automation_surveillance/services.json` when it should be polled.

### `install_services.sh` (sudo required)

```sh
sudo ./install_services.sh --all                  # every installable service, including Tools/
sudo ./install_services.sh presence_check_v2      # one service (".service" suffix optional)
sudo ./install_services.sh                        # list available services
```

Checks every selected service before changing anything. It stops with instructions if any of these is true:
- A service file or its Python script is missing.
- A script is outside `/home/pi/automations` or its supported subdirectories.
- A file has Windows line endings, or a script has a syntax error.

The installer normalizes line endings across the root and `Actions/`, `Spectres/`,
`Routers/`, and `Tools/`, then runs the syntax checker before service validation.
Use the quick-start bootstrap if the shell scripts themselves have CRLF endings.
Services in these folders are discovered automatically; `--all` excludes
`omada_presence_automation`.

When the checks pass, it copies the unit files to `/etc/systemd/system`, reloads systemd, then enables and starts each service. It also confirms each one is still running. If a service fails to start, it prints the `journalctl` command to use.

### `reinstall_services.sh` (sudo required)

Use this after editing Python scripts or service files in `/home/pi/automations`. It accepts the same service name or `--all` options, then runs the installer to validate the scripts, install updated unit files, and restart the selected services.

```sh
sudo ./reinstall_services.sh presence_check_v2
sudo ./reinstall_services.sh --all
```

### `check_python_syntax.sh` (no sudo)

```sh
./check_python_syntax.sh
```

Normalizes line endings and byte-compiles the listed automation scripts, including the MQTT activity logger in `Tools/`, reporting missing files or syntax errors. It needs write access to the files it normalizes.

Unlike service discovery, the `python_files` list is explicit. When adding a
script, register it in `check_python_syntax.sh`. The current list includes all
virtual devices and routers, including front yard, bug zapper, Christmas tree,
and outdoors.

### `remove_stale_services.sh` (sudo required)

```sh
sudo ./remove_stale_services.sh
```

Disables and removes legacy `wyze_parking_tree_sunset`,
`wyze_parking_tree_sunrise_off`, `wyze_parking_tree_midnight_off`,
`night_holdoff_matter`, and `kitchen_morning` systemd units, then reloads systemd.
It does not delete Python scripts or remove `omada_presence_automation`.

## Uninstall retired services from the Pi

If you are retiring services from this automation set (currently `night_holdoff_matter` and `omada_presence_automation`), remove them from systemd and from `/home/pi/automations`:

```sh
cd /home/pi/automations

for s in night_holdoff_matter omada_presence_automation; do
    sudo systemctl disable --now "$s.service" 2>/dev/null || true
    sudo rm -f "/etc/systemd/system/$s.service"
    sudo rm -f "/etc/systemd/system/multi-user.target.wants/$s.service"
done

sudo systemctl daemon-reload
sudo systemctl reset-failed

rm -f /home/pi/automations/night_holdoff_matter.py \
      /home/pi/automations/night_holdoff_matter.service \
      /home/pi/automations/omada_presence_automation.py \
      /home/pi/automations/omada_presence_automation.service \
      /home/pi/automations/Actions/omada_presence_automation.py \
      /home/pi/automations/Actions/omada_presence_automation.service
```

Verify they are gone:

```sh
systemctl list-unit-files --type=service | grep -E 'night_holdoff_matter|omada_presence_automation' || true
find /home/pi/automations -maxdepth 2 -type f \
    \( -name 'night_holdoff_matter.*' -o -name 'omada_presence_automation.*' \)
```

## Removing stale renamed services from the Pi

When you move from the old filenames to the new yard automation names, the old systemd unit files can remain enabled and continue to run even after you copy the new scripts onto the Pi. Remove them explicitly so only the new names remain active.

Check for old service names first:

```sh
sudo systemctl list-unit-files --type=service | grep 'wyze_parking_tree_'
```

If you still see the old units, disable and remove them:

```sh
sudo systemctl disable --now wyze_parking_tree_sunset.service
sudo systemctl disable --now wyze_parking_tree_sunrise_off.service
sudo systemctl disable --now wyze_parking_tree_midnight_off.service

sudo rm -f /etc/systemd/system/wyze_parking_tree_sunset.service \
           /etc/systemd/system/wyze_parking_tree_sunrise_off.service \
           /etc/systemd/system/wyze_parking_tree_midnight_off.service

sudo rm -f /etc/systemd/system/multi-user.target.wants/wyze_parking_tree_sunset.service \
           /etc/systemd/system/multi-user.target.wants/wyze_parking_tree_sunrise_off.service \
           /etc/systemd/system/multi-user.target.wants/wyze_parking_tree_midnight_off.service

sudo systemctl daemon-reload
```

Then install the new services:

```sh
sudo ./install_services.sh --all
```

This installs the renamed units such as `yard_sunset_automation.service`, `yard_sunrise_automation.service`, and `yard_midnight_automation.service`, while leaving the underlying MQTT topics and device behavior unchanged.

## Day-to-day commands

| Task | Command | sudo? |
|---|---|---|
| Check one service's status | `systemctl status <name>.service` | No |
| Follow a service's logs | `journalctl -u <name>.service -f` | No (yes if your user isn't in the `adm`/`systemd-journal` group) |
| Restart a service after editing its script | `sudo systemctl restart <name>.service` | Yes |
| Reinstall a service after editing its `.service` file | `sudo ./install_services.sh <name>` | Yes |
| Stop and disable a service | `sudo systemctl disable --now <name>.service` | Yes |

## Configuration notes

- MQTT credentials come from the git-ignored root `automation_credentials.py`.
  Device topics, schedules, and latitude/longitude are configured in the relevant scripts.
- Services use `User=pi` and paths under `/home/pi/automations`; virtual devices
  use `/home/pi/automations/Spectres` as their working directory. Routers use the
  repository root and set `PYTHONPATH=/home/pi/automations`.
- If changing user or deployment directory, update `User=`, `WorkingDirectory=`,
  `ExecStart=`, and any `PYTHONPATH` entries in service files, `AUTOMATIONS_DIR`
  in `install_services.sh`, `SCRIPT_DIR` in `check_python_syntax.sh`, and the
  hard-coded normalization paths in `reinstall_services.sh`.
