# Debugging kitchen Zigbee lights

These instructions run on the Linux hosts running Zigbee2MQTT, Mosquitto, and
the automation services, not in Windows PowerShell. They do not change the
Python automations. Service names, container names, installation paths, and
the `zigbee2mqtt` base topic below are examples; verify yours first.

## What to capture

For strips that turn on and then immediately turn off, collect three layers:

1. MQTT commands and state reports, including their actual payloads.
2. Zigbee2MQTT debug logs showing conversion to Zigbee commands and replies.
3. Optionally, Mosquitto debug logs identifying which client published a command.

Broker debug logs are not a substitute for payload capture: they generally
show client IDs, topics, flags, and payload sizes, not the payload contents.
MQTT subscribers do not normally receive the original publisher's client ID.
No single one of these logs proves the physical light's condition.

Start capture before reproducing the problem. Record the incident time,
affected strips, physical behavior, device model/manufacturer identifiers,
firmware, and Zigbee2MQTT version. Synchronize clocks on all hosts:

```sh
date --iso-8601=seconds
timedatectl status
```

The early-morning automation sends the following to each eligible strip:

```json
{"state":"ON","brightness":127,"color_temp":500}
```

It does not specify a transition; device-specific or global defaults may apply.
Save those settings too, without sharing credentials or Zigbee network keys.

## 1. Locate services, configuration, and existing logs

For systemd installations:

```sh
systemctl status zigbee2mqtt.service mosquitto.service --no-pager
systemctl cat zigbee2mqtt.service mosquitto.service
systemctl show zigbee2mqtt.service -p WorkingDirectory -p ExecStart -p EnvironmentFiles
sudo journalctl -u zigbee2mqtt.service -u mosquitto.service -n 100 --no-pager
```

Zigbee2MQTT commonly uses `/opt/zigbee2mqtt/data/configuration.yaml`, but its
data directory can be overridden. Mosquitto commonly uses
`/etc/mosquitto/mosquitto.conf`, which may load `/etc/mosquitto/conf.d/*.conf`.
Inspect the effective service command and included files before editing.
Configuration and unit files can contain secrets: do not publish them wholesale.

For Docker, use `docker ps` and inspect the container's mounts and logging
configuration locally. Zigbee2MQTT's container data directory is commonly
`/app/data`; edit its corresponding host-mounted configuration.
For Home Assistant apps/add-ons, use the app's configuration and Logs page,
not unrelated host service files. Available log history depends on retention.

Back up each configuration file before editing. For example, after verifying
the paths:

```sh
sudo cp -p /opt/zigbee2mqtt/data/configuration.yaml /opt/zigbee2mqtt/data/configuration.yaml.before-debug
sudo cp -p /etc/mosquitto/mosquitto.conf /etc/mosquitto/mosquitto.conf.before-debug
```

Back up any included file you actually change as well.

## 2. Enable Zigbee2MQTT debug logging

Merge these settings into the existing `advanced:` mapping in
`configuration.yaml`; do not create a second `advanced:` section or replace
unrelated settings:

```yaml
advanced:
  log_level: debug
  log_output:
    - console
    - file
  log_rotation: true
  log_directories_to_keep: 3
  log_debug_to_mqtt_frontend: false
```

Record and temporarily remove namespace overrides or debug-ignore filters
that would hide relevant messages. Preserve their original values for rollback.
For an initial short capture, full debug is useful; adapter-level logs can be
very noisy. Debug messages are not normally sent to MQTT or the frontend.
Read the file/console logs rather than assuming the frontend shows everything.

Restart during a safe window; lighting automation is interrupted briefly:

```sh
sudo systemctl restart zigbee2mqtt.service
systemctl status zigbee2mqtt.service --no-pager
sudo journalctl -u zigbee2mqtt.service -n 60 --no-pager
```

Verify that debug lines actually appear. For Docker, restart the appropriate
container instead; for an app/add-on, use its restart control.
The frontend also supports runtime log-level changes, but verify whether the
change persists in your installed version.

### Retrieve Zigbee2MQTT logs

File logging defaults to `data/log/%TIMESTAMP%/log.txt`, relative to the
installation's working directory; configured paths take precedence.
Files are line-oriented text containing timestamps, severity, namespaces, and
messages, sometimes with embedded JSON. They are not a JSON array or a packet
capture. Namespaces include `z2m` (application), `zh` (Zigbee library), and `zhc`
(device converters).

Rotation is documented as approximately three 10 MB files per log directory.
`log_directories_to_keep` controls directory retention, not a strict global
disk quota. Copy the relevant directory promptly, including rotated files.
Do not disable rotation for unattended recording.

To export the console journal for an example incident window:

```sh
sudo journalctl -u zigbee2mqtt.service \
  --since "2026-11-19 05:55:00" --until "2026-11-19 06:05:00" \
  -o short-iso-precise --no-pager > ~/zigbee-incident.txt
```

Replace dates/times with the incident's host-local window. For live viewing:

```sh
sudo journalctl -u zigbee2mqtt.service -f -o short-iso-precise
```

Ctrl+C stops the viewer, not logging. For a container named `zigbee2mqtt`:

```sh
docker logs --timestamps --since 15m zigbee2mqtt > ~/zigbee-container.txt 2>&1
```

Docker captures console output only. Its log driver and rotation configuration
determine history; file logs inside the data mount are separate.

## 3. Capture MQTT payloads

The repository's [MQTT activity logger](Tools/toolsREADME.md#mqtt-activity-logger)
can already do this without changing broker logging. Its UTF-8 JSON Lines files
contain one event per line, timestamps, topics, payloads, and delivery flags.
Payloads are strings inside the outer JSON. Default retention is 28 calendar
days, with no per-day byte cap. Follow its documented service setup for an
overnight capture; avoid running duplicate captures unnecessarily.

For a temporary, narrower capture, run from the repository directory:

```sh
python3 Tools/mqtt_activity_logger.py \
  --topic 'zigbee2mqtt/Fridge LED Strip/#' \
  --topic 'zigbee2mqtt/Sink LED Strip/#' \
  --topic 'zigbee2mqtt/Kitchen Presence' \
  --topic 'zigbee2mqtt/FoyerStairMotion' \
  --topic 'cmnd/kitchenGhostly/#' \
  --topic 'stat/kitchenGhostly/#' \
  --topic 'lights/kitchenGhostly/#'
```

The strip filters include their base state topics and `/set`, `/get`, and
availability subtopics. Leave the terminal connected; Ctrl+C ends capture.
Output defaults to `Tools/logs/mqtt_activity.YYYY-MM-DD.jsonl`.
Check startup/subscription events for errors or capture gaps.

Alternatively install `mosquitto-clients` on Debian/Raspberry Pi OS if missing.
Use your normal broker host, authentication, and TLS configuration:

```sh
mosquitto_sub -h BROKER_HOST \
  -t 'zigbee2mqtt/Fridge LED Strip/#' \
  -t 'zigbee2mqtt/Sink LED Strip/#' \
  -F '%j' > ~/kitchen-mqtt.jsonl
```

Modern `mosquitto_sub` supports `%j`: timestamped JSON per message with a quoted,
escaped payload, so plain text and JSON messages both work. Do not use `%J`,
which assumes every payload is valid JSON. Check your installed client's
`man mosquitto_sub` for format support and secure client configuration-file
options. Do not put real passwords in this guide, shell history, or shared
command lines. Existing TLS/ACL restrictions must remain enabled.

Capture is prospective, not historical. Initially delivered retained messages
can predate subscription; their receipt timestamp is not their publication
time. An `ON` state report is also not confirmation of visible light output.

## 4. Optional: increase Mosquitto broker logging

Use this when you need to correlate commands with publishing client IDs.
Edit the active configuration, keeping the existing log destination. Temporarily
set the logging types and timestamp options to:

```conf
log_type all
connection_messages true
log_timestamp true
log_timestamp_format %Y-%m-%dT%H:%M:%S%z
```

Do not append contradictory `log_type none` or duplicate singleton options in
another included file. `all` is broker-wide and can generate substantial traffic
to the log. It is not topic-filtered.

If existing destinations are unsuitable, choose one appropriate destination:

```conf
# Console, normally collected by systemd or Docker:
log_dest stderr
# Or a file in a directory writable by the Mosquitto service user:
# log_dest file /var/log/mosquitto/mosquitto.log
```

Only one file destination is allowed. Multiple other destinations can duplicate
storage. `log_dest topic` does not publish debug messages; do not rely on it for
this capture. Do not change listeners, credentials, ACLs, or persistence settings.

Logging options support configuration reload. On a systemd installation, signal
the running broker without deliberately disconnecting clients:

```sh
sudo systemctl kill --kill-whom=main --signal=HUP mosquitto.service
systemctl status mosquitto.service --no-pager
sudo journalctl -u mosquitto.service -n 60 --no-pager
```

If using a container named `mosquitto`, the equivalent is
`docker kill --signal=HUP mosquitto`. Use the deployment's supported control
for an app/add-on. Verify the reload and new logs; do not assume success.
If a restart is necessary, schedule the broker interruption.

### Retrieve Mosquitto logs

Broker file logs are plain text. Default timestamps are Unix epoch seconds;
the format above changes them to readable local timestamps with a timezone
offset. Look for `Received PUBLISH from CLIENT_ID` and the target topic,
then correlate with the payload capture. `Sending PUBLISH to CLIENT_ID`
describes delivery to a subscriber, not the original publisher.

For journal logging:

```sh
sudo journalctl -u mosquitto.service \
  --since "2026-11-19 05:55:00" --until "2026-11-19 06:05:00" \
  -o short-iso-precise --no-pager > ~/mosquitto-incident.txt
```

For file logging, inspect the configured file and rotated siblings, commonly
under `/var/log/mosquitto`. `sudo tail -F /var/log/mosquitto/mosquitto.log`
follows rotation. For Docker use `docker logs` as above with its container name.
Mosquitto's persistence database (`mosquitto.db`) is binary broker state, not
a historical message log.

## 5. Review and correlate

Useful tools: `journalctl`, `less`, `grep`/`zgrep`, `jq` for JSON Lines, and
optionally MQTT Explorer for live inspection. Install missing utilities using
your Linux package manager. No Wireshark or Zigbee sniffer is needed initially.
Never upload private logs to public online viewers.

```sh
less ~/zigbee-incident.txt
grep -nE 'Fridge LED Strip|Sink LED Strip|moveToLevel|moveToColorTemp|genOnOff|error' ~/zigbee-incident.txt
jq -c 'select(.event == "message") | {timestamp, topic, payload, retain}' Tools/logs/mqtt_activity.2026-11-19.jsonl
jq -c '{tst, topic, payload, retain}' ~/kitchen-mqtt.jsonl
```

Use `zgrep` for compressed `.gz` rotations. Keep the unfiltered incident window;
Zigbee-level messages may identify devices by IEEE address rather than name.
Console timestamps may have different precision from MQTT receipt timestamps,
and network buffering can shift their apparent order.

Retrieve related automation journals as described in
[Kitchen Flicker Debugging](Tools/flickerDebug.md), also including
`-u kitchen_early_morning_on.service`. There are no historical logs to recover
for traffic that was never captured or entries already rotated away.

Interpret the sequence:

- Another `/set` command immediately before blackout suggests a competing
  publisher; correlate broker client IDs and automation logs.
- Only the expected ON payload, followed by unexpected Zigbee commands, points
  toward conversion/configuration behavior worth investigating.
- Expected Zigbee commands but unexpected physical output leaves controller
  firmware, power supply, wiring, and other Zigbee controls as possibilities.
  Bindings, groups, or remotes can act without a corresponding MQTT `/set`.
- A successful MQTT publish or Zigbee acknowledgement is not proof that the
  strip reached or maintained the requested physical state.

Transfer exported files using SCP/SFTP if needed. Review for passwords,
network keys, addresses, device names, occupancy patterns, and other private
data before sharing. Do not share complete configuration/data directories.

## 6. Restore normal logging

1. Restore the original Zigbee2MQTT logging values, normally `log_level: info`,
   and restore any namespace overrides/filters. Keep rotation enabled.
   Leave `log_debug_to_mqtt_frontend: false` unless specifically needed.
   Restart Zigbee2MQTT and verify normal operation and log level.
2. Restore the original Mosquitto logging options/destinations and reload with
   HUP again. A typical normal set is `log_type error`, `log_type warning`,
   `log_type notice`, and `log_type information` on separate lines, without
   `log_type all` or `log_type debug`. Verify the broker stays active.
3. Stop temporary subscribers with Ctrl+C. If the repository capture service
   was enabled only for diagnosis, use
   `sudo systemctl disable --now mqtt_activity_logger.service`.
   Do not disable an existing production capture service unintentionally.
4. Archive the incident window, then remove only identified, no-longer-needed
   exports. Restoring a log level does not remove previously written logs.

Prefer restoring just your recorded edits if other administrators changed the
configuration meanwhile, rather than overwriting their work with an old backup.

## Storage and long-running capture

Normal logging can remain enabled, but each destination needs its own retention
policy. Rotation limits storage, not cumulative SD-card writes or wear:

- Zigbee2MQTT file rotation and directory retention cover its file output only.
- Mosquitto file output needs distribution-provided `logrotate` or an equivalent
  policy. Inspect `/etc/logrotate.d/mosquitto` if present. Rotation must reopen
  the broker log with HUP; daily rotation alone can allow a very large debug file
  before the next run. Do not install competing rotation rules.
- Journald is a separate binary log store read through `journalctl`.
  `journalctl --disk-usage` shows its usage. `journalctl --list-boots` helps
  establish retained history; volatile journals may disappear on reboot.
  Administrators can bound persistent storage with `SystemMaxUse` and
  `SystemKeepFree`, volatile storage with `RuntimeMaxUse`, and age with
  `MaxRetentionSec` in a journald drop-in. These settings affect all services.
  Rate limiting can discard messages; look for suppression warnings.
- Docker's logging driver needs its own rotation/storage limits.
- MQTT JSONL captures and exported reports are additional files. The repository
  logger's time-based retention does not prevent a busy day filling the disk.

Monitor the filesystems actually holding logs:

```sh
df -h
df -i
sudo journalctl --disk-usage
sudo du -sh /var/log/mosquitto /opt/zigbee2mqtt/data/log
```

Adjust paths before running. Measure growth during representative traffic before
choosing a retention budget. For scale, 1 KB per record at 100 records/second is
about 8.6 GB/day before rotation/compression. Full debug can add CPU, I/O, network
traffic if forwarded, and timing changes; full disks can break unrelated services.
For permanent history prefer normal service logging plus a bounded, narrow MQTT
capture, ideally on SSD or protected remote storage. Remote logs require suitable
access controls, encryption, retention, and handling of network outages.

## Official references

- [Zigbee2MQTT logging options](https://www.zigbee2mqtt.io/guide/configuration/logging.html)
- [Zigbee2MQTT MQTT topics and messages](https://www.zigbee2mqtt.io/guide/usage/mqtt_topics_and_messages.html)
- [Mosquitto configuration and logging](https://mosquitto.org/man/mosquitto-conf-5.html)
- [mosquitto_sub capture formats](https://mosquitto.org/man/mosquitto_sub-1.html)
- Local manuals: `man journalctl`, `man journald.conf`, `man logrotate`.
