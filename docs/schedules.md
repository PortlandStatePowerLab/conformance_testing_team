# Writing schedules

A schedule is a list of timed rows: CTA commands, water draws and one Test
End. You can write it in the GUI editor or in the workbook
`software/schedules/conformance_test_schedule_main.xlsx`. Both become the same
canonical CSV format (see [the main README](../README.md#run-a-test-from-the-command-line)
for how the workbook is imported).

- [Rows and derived fields](#rows-and-derived-fields)
- [CTA command durations and efficiency](#cta-command-durations-and-efficiency)
- [Outside communication](#outside-communication)
- [Water draw types](#water-draw-types)
- [Cut-in draws](#cut-in-draws)
- [Temp Drop draws and TBD starts](#temp-drop-draws-and-tbd-starts)
- [TBD Test End](#tbd-test-end)
- [How recovery is detected](#how-recovery-is-detected)
- [FHR Temp Drop draws](#fhr-temp-drop-draws)
- [FHR Final draw and the one-hour end](#fhr-final-draw-and-the-one-hour-end)

## Rows and derived fields

Pick the action and enter only the values you control. Python derives
`event_id`, `event_type` and the expected operational states from the action,
so the workbook needs no Excel formulas. `phase` is optional and only
descriptive.

## CTA command durations and efficiency

- **Basic DR commands:** `event_duration_minutes` is a whole number from 1 to
  2150, or `max`. The duration is rounded up to the next value CTA-2045 can
  encode, so the event never expires early.
- **Advanced Load Up:** numeric durations are exact minutes. `max` means
  65535 minutes (the 16-bit maximum).
- **Suggested efficiency** (optional, in the GUI): leave it blank to omit the
  optional payload byte, or enter 0 to 10. 0 is off, 1 is least efficient, 9
  is most efficient, and 10 asks for vacation mode (an SGD does not have to
  support it). Older schedules without this column keep the original 7-byte
  request.

## Outside communication

**Automatic Outside Communication** is checked by default in the GUI. The CTA
controller then sends its own Outside Communication heartbeat every four
minutes. CTA command times stay as you entered them, and no Outside
Communication rows or lead-ins are added. The CTA controller on the station
must be built with `--outside-comm` support.

Uncheck it to schedule every Outside Communication command yourself. For a
15-second lead-in, add both the Outside Communication row and the CTA command
at the times you want. State and commodity polling continue as normal. Remove
manual Outside Communication rows before you switch back to automatic mode.

The choice is saved in the CSV's optional `automatic_outside_communication`
column and copied into each run. Schedules without the column use automatic
mode. From the command line, `HEARTBEAT=false` (make) or
`--disable-outside-communication-heartbeat` (runner) selects manual mode.
Normal shutdown still sends Run Normal and reports outside communication
disconnected after the test.

The shared schedule list has three manual examples:

| Schedule | Rows |
|---|---|
| `Manual-OutsideComm-LU-Repeat` | Outside Communication at 0:00, Load Up at 0:15, Load Up at 13:00, end at 30:00 |
| `Manual-OutsideComm-Shed` | Outside Communication at 0:00, Load Up at 0:15, Shed at 13:00, end at 30:00 |
| `Manual-OutsideComm-Restore` | Outside Communication only, at 31:15, end at 41:15 |

Load Up and Shed durations in these are 60 minutes.

## Water draw types

| Type | Stops when | Start |
|---|---|---|
| `Volume` | the target volume is reached | fixed time, or `TBD` after a Cut-in, Temp Drop or FHR Temp Drop |
| `Cut-in` | the heater cuts in (OpState) | `TBD`; must be the first draw |
| `Temp Drop` | outlet falls to the station setpoint minus Temp Drop | fixed time, or `TBD` after another draw |
| `FHR Temp Drop` | outlet falls to this draw's own peak minus Temp Drop | see [FHR Temp Drop draws](#fhr-temp-drop-draws) |
| `FHR Final` | after at least 30 s, outlet reaches the previous draw's cut-off | `TBD`; last draw |

The `Time (min)` column (`max_draw_minutes`, shown in the GUI as
**Max time (min)**) limits how long a draw may run. Temp Drop draws need the
station's `temperature_setpoint_f` in its equipment record.

## Cut-in draws

A `Cut-in` draw uses `TBD` for its start and needs only Max time. It:

1. waits for a fresh cut-out OpState after the first CTA command,
2. draws until the matching cut-in OpState, then closes the valve,
3. waits for the next cut-out (the recovery).

Max time applies only while the valve is open. After cut-in closes the valve,
a fixed 12-hour limit applies to the wait for the recovery cut-out.

A Cut-in must be the first water draw. The next draw must be a Volume, Temp
Drop or FHR Temp Drop with a `TBD` start. A Volume or Temp Drop draw starts
as soon as the recovery cut-out is seen; an FHR Temp Drop draw starts 5
minutes after it. The station uses the OpState records the CTA controller
already logs every 30 seconds; it sends no extra CTA reads.

## Temp Drop draws and TBD starts

After a Temp Drop, the next Volume or Temp Drop must use `TBD`. Later Temp
Drop draws also use `TBD` after Volume draws.

A `TBD` draw starts when the heater finishes recovering from the previous
draw: after the valve closes, a running OpState followed by idle releases the
next draw at once. Heating that is already running when the valve closes
counts. If the heater stays idle, it has 30 minutes to start heating; if it
never does, the test ends and the remaining draws are logged as skipped.
Recovery heating has a 12-hour limit from when it is first seen.

## TBD Test End

- After a final Temp Drop, FHR Temp Drop or `TBD` Volume draw, a `TBD` Test End
  keeps recording for 30 minutes after the valve closes. If heating is running,
  or starts in that window, the test waits for idle and then records another
  30 minutes. Only that first heating phase extends the timer; later cycles do
  not.
- After an `FHR Final` draw, a `TBD` Test End ends the test when that draw ends.
- A fixed Test End always stops the test at its scheduled time.

## How recovery is detected

OpState decides recovery:

| OpState meaning | Codes |
|---|---|
| running | 1, 2, 3, 7, 12, 13 |
| idle | 0, 4, 6, 8, 11, 14 |

Electrical power is still recorded in `power.csv` as supporting evidence, but
it does not override OpState, except for FHR Temp Drop draws (below).

Invalid states, failed reads and readings older than two minutes cannot
release a draw or finish an observation. If no fresh state arrives, the wait
fails 12 hours after the observation deadline. Schedule duration previews
include the recovery allowances; they are estimates, not the real start times
of `TBD` draws.

## FHR Temp Drop draws

`FHR Temp Drop` follows the DOE first-hour rating rule for heat pump water
heaters with supplemental resistive heating: start each draw right after the
first of either the compressor or the uppermost resistive element cuts out.

It uses the same fields as Temp Drop (Temp Drop and Max time) but stops as
DOE requires: when the outlet falls to this draw's own maximum outlet
temperature (T\*max,i, taken from 15 seconds after the valve opens) minus the
Temp Drop value, for 20 samples in a row. A regular Temp Drop stops at the
station setpoint minus Temp Drop. Each FHR draw's peak and stop temperatures
are recorded in its `WATER_DRAW_STOPPED` log line.

**First draw.** Either give it a fixed start time, or follow the DOE start:
Run Normal at 00:00:00, then a `TBD` Cut-in (the preconditioning draw: open on
cut-out, close on cut-in), then `TBD` FHR Temp Drop draws. The first FHR draw
then starts 5 minutes after the Cut-in's recovery cut-out (OpState idle, that
is, all temperature controllers satisfied), as DOE specifies for heaters whose
internal tank temperatures cannot be measured. It is logged as a
`draw_release` with trigger `cut_out_plus_5_min`.

**Later draws** must use `TBD` and may follow a Volume, Temp Drop or FHR Temp
Drop draw.

**Element cut-out.** OpState cannot tell which heat source runs, so element
cut-out comes from `power.csv`: after the previous valve closes, 3000 W or
more means the element is on, and under 1500 W for 5 seconds means it is off.
If the element never runs, a fresh idle OpState (compressor cut-out) releases
the draw instead. A compressor cut-out while the element is still on is not
detected. Power readings older than 150 seconds, or with a status other than
`ok`, cannot release a draw. The 30-minute heating window, 12-hour recovery
limit and test-ending rules are the same as for other `TBD` draws.

**The 125 ± 5 °F condition.** DOE allows the element cut-out start only when
the water above the thermostat is within 125 ± 5 °F; otherwise the next draw
starts at compressor cut-out. The stations cannot measure that temperature
before a draw, so:

- By default the condition is assumed. Each release is logged in
  `orchestrator_events.csv` as `draw_release` with its `trigger`
  (`element_cut_out` or `compressor_cut_out`) and `temperature_condition`
  (`assumed_not_measured` for element cut-out, `not_applicable` otherwise).
  As evidence after the fact, the event timeline and Data page show the peak
  outlet temperature in the first 60 seconds of each draw released by element
  cut-out, and whether it was in range.
- For a heater known not to meet it, set
  `"fhr_release_on_element_cut_out": false` in its private equipment record
  (see [saved_data/equipment/README.md](../saved_data/equipment/README.md)).
  Element on/off is still logged, but FHR draws start only at compressor
  cut-out (fresh idle OpState). HPWH-C is an example: on 2026-11-27 its element
  cut out with the top of the tank at about 113-115 °F.

## FHR Final draw and the one-hour end

DOE first-hour rating counts only the draws that fit in one hour from the
start of the first draw. To end the test that way, add an `FHR Final` draw
(start `TBD`, Max time only) after the FHR Temp Drop draws and before a `TBD`
Test End. `software/gui/gui_schedules/FHR-DOE-1hr.csv` is a ready example for
HPWH-C (Run Normal, Cut-in, one FHR Temp Drop, FHR Final). Heaters that
recover faster need more FHR Temp Drop rows; any not started within the hour
are skipped. FHR Final must follow an FHR Temp Drop and be the last draw.
Without an FHR Final draw there is no one-hour limit: FHR Temp Drop draws
continue until the schedule's Test End.

The hour starts when the first FHR Temp Drop draw is launched (logged as
`fhr_one_hour` `clock_started`, a few seconds before its valve opens). At one
hour:

- If a draw is running, it finishes by its own rule and the test ends
  (`fhr_one_hour` `draw_in_progress`). FHR Final is skipped.
- Otherwise any wait for the next cut-out is cancelled, FHR Temp Drop draws not
  yet started are skipped (`water_draw_skipped`, reason
  `fhr_one_hour_reached`), and FHR Final starts (`draw_release`, trigger
  `fhr_one_hour`). As Appendix E specifies, it runs at least 30 seconds and
  then stops at the first outlet reading at or below the previous draw's
  cut-off temperature (T\*min,n-1: that draw's peak minus its Temp Drop, from
  its `WATER_DRAW_STOPPED` line). Its own `WATER_DRAW_STOPPED` line records
  `exceeded_cutoff_in_min_run`. `false` means no outlet reading was above the
  cut-off within 30 seconds, so DOE gives the draw zero credit (V\* = 0); the
  Live and Data pages show this. The test ends when the final draw ends.

If heating is not seen within 30 minutes after an FHR draw, no more FHR Temp
Drop draws start, but FHR Final still runs at one hour. If the previous
draw's cut-off is unknown (for example in a run without water output), FHR
Final is skipped with reason `previous_cut_off_unknown`. On HPWH-C only one
FHR Temp Drop fits in the hour, so a run takes about 5 hours
(preconditioning recovery, the first draw, then the final draw at one hour).
