# CTA

Python-side knowledge of the CTA-2045 protocol. The protocol itself (serial
link, message encoding, schedule execution, logging) lives in the separate C++
`cta2045_controller` repository, checked out next to this one on each Pi
(`../cta_2045_controller`; build it with `make build_cta`).

Not here: compiling schedules for the controller
([scheduling](../scheduling/README.md)) or reading its event log during a run
(`CtaEventReader` in the [runner](../runtime/README.md#reading-cta_eventscsv)).

## Modules

| Module | Role |
|---|---|
| `cta_operational_states.py` | OpState codes and names (0-14); expected states per command (`EXPECTED_STATES_BY_ACTION`); cut-in/cut-out states per command (`CUT_IN_STATES_BY_ACTION`) |
| `wh_information.py` | `read_wh_information()`: run the controller binary once (stdin `q`) with logs in a temporary folder, then decode device information and capability bits. Used by the GUI's Get WH Info |

## Controller interface

The runner and `wh_information` talk to the controller only through:

- command-line flags: `--schedule`, `--outside-comm=auto|manual`
- its working directory, which holds the compiled `schedule.csv`
- environment variables for log paths: `CTA_EVENT_LOG_PATH`,
  `CTA_COMMODITY_LOG_PATH`, `CTA_RAW_MESSAGE_LOG_PATH`,
  `CTA_DEVICE_INFO_LOG_PATH`, `CTA_PRIVATE_DEVICE_INFO_LOG_PATH`, plus
  `CTA_EQUIPMENT_ID`
- stdin: `z` returns the heater to normal and exits; `q` quits
- the CSV logs it writes (`cta_events.csv`, `cta_commodity.csv`,
  `cta_raw_messages.csv`, `cta_device_information.csv`,
  `cta_serial_frames.csv`)

Paths to the binary and its directory are in `software/common/paths.py`.

The public `cta_device_information.csv` keeps only the allowlisted fields; see
[saved_data/equipment/README.md](../../saved_data/equipment/README.md#cta-device-information-output).
