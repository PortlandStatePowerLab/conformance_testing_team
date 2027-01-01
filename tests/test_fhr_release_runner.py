"""Exercise FHR Temp Drop release in the orchestrator with virtual time."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from software import conformance_test_runner as runner
from software.runtime.first_cut_out_release import CUT_OUT_DEBOUNCE_SECONDS
from software.runtime.power_csv_reader import PowerReading
from software.scheduling.schedule_parser import load_schedule

ELEMENT_WATTS = 5400.0
COMPRESSOR_WATTS = 380.0
COMPRESSOR_OFF_AT = 9000


class FhrReleaseRunnerTests(unittest.TestCase):
    def simulate(self, power_at, state_at=None, cut_in_first=False, equipment_extra=None,
                 final=False, draw_seconds=None, cut_offs=None, automatic=False, deferred=False):
        """Run a schedule with 1 s virtual ticks.

        Default: FHR (fixed) -> FHR (TBD) -> TBD end. With ``cut_in_first``:
        Run Normal -> Cut-in -> FHR (TBD) -> FHR (TBD) -> TBD end (DOE preconditioning).
        ``final`` adds an FHR Final draw before the end. ``draw_seconds`` maps
        event ids to how long each draw runs (default: ends at once);
        ``cut_offs`` maps event ids to the stop_temp_f each draw logs.
        """
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            source = root / "schedule.csv"
            source.write_text("test fixture")
            equipment = root / "WH-station1.json"
            equipment.write_text(json.dumps(dict(equipment_id="fixture", temperature_setpoint_f=125, **(equipment_extra or {}))))
            fixture = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-Normal.csv"
            original = load_schedule(fixture)
            first = replace(original[-2], draw_type="fhr temp drop", offset_seconds=0, source_row=3)
            second = replace(first, event_id="second", dependent_end=True, offset_seconds=50000, source_row=4)
            end = replace(original[-1], offset_seconds=100000, source_row=5)
            events = [replace(original[0], source_row=2), first, second, end]
            if cut_in_first:
                run_normal = replace(original[1], offset_seconds=0, source_row=2)
                cut_in = replace(original[-2], event_id="precondition", draw_type="cut-in", dependent_end=True,
                                 temp_drop_f=None, max_draw_minutes=30.0, offset_seconds=0, source_row=3)
                fhr_1 = replace(original[-2], event_id="fhr_1", draw_type="fhr temp drop", dependent_end=True,
                                offset_seconds=50000, source_row=4)
                fhr_2 = replace(fhr_1, event_id="fhr_2", source_row=5)
                events = [run_normal, cut_in, fhr_1, fhr_2, replace(end, source_row=6)]
            if final:
                fhr_final = replace(original[-2], event_id="final", draw_type="fhr final", dependent_end=True,
                                    temp_drop_f=None, max_draw_minutes=10.0, offset_seconds=60000,
                                    source_row=events[-1].source_row)
                events = events[:-1] + [fhr_final, replace(events[-1], source_row=fhr_final.source_row + 1)]
            if automatic:
                events = load_schedule(fixture.with_name("FHR-Shed-at-first-draw.csv" if deferred else "FHR-DOE-1hr.csv"))
                events = [replace(e, fhr_grid_emergency=True) for e in events]
                samples = runner.fhr_cycle.HeatingSamples()
                stack.enter_context(patch.object(runner.fhr_cycle, "read_sample",
                    side_effect=lambda path: samples.observe(clock[0], power_at(clock[0]))))
                self.schedule = stack.enter_context(patch.object(runner.fhr_cycle, "update_schedule"))
            args = runner.build_parser().parse_args([])
            args.master_schedule = source
            args.cta_binary = source
            args.cta_schedule = root / "schedule.csv"
            args.cta_controller_dir = root
            args.sensor_configuration = None
            args.no_publish_results = True
            args.enable_water_output = automatic
            clock = [0.0]
            launched = []
            stop_temps = {}

            def sleep(seconds):
                clock[0] += 1 if seconds == 0.2 else seconds
                if clock[0] > 20000:
                    raise AssertionError("Runner did not finish")

            def states():
                if state_at is not None:
                    state = state_at(clock[0])
                else:
                    state = 1 if 100 <= clock[0] < COMPRESSOR_OFF_AT else 0
                updates = [runner.CtaLogUpdate("operational_state", "", "", "ok", state)]
                if cut_in_first:
                    updates.insert(0, runner.CtaLogUpdate("command_completed", "run_normal_1", "run_normal", "ok", None))
                return updates

            def power():
                return [PowerReading("", power_at(clock[0]))]

            def launch(event, *unused, **kwargs):
                launched.append((event.event_id, clock[0]))
                if "stop_temp_f" in kwargs and "credit_after" not in kwargs:
                    stop_temps[event.event_id] = kwargs["stop_temp_f"]
                (root / f"{event.event_id}.log").write_text("WATER_DRAW_READY {}\nWATER_DRAW_STOPPED " + json.dumps(
                    {"stop_temp_f": (cut_offs or {}).get(event.event_id), "volume_gal": 40.0}) + "\n")
                managed = Mock(event_id=event.event_id)
                ends_at = clock[0] + (draw_seconds or {}).get(event.event_id, 0)
                if automatic:
                    opened = clock[0] + 2
                    timestamp = datetime.fromtimestamp(opened, timezone.utc).isoformat()
                    (root / f"{event.event_id}.log").write_text(
                        "WATER_DRAW_VALVE_OPEN " + json.dumps(dict(monotonic=opened, timestamp_pacific=timestamp))
                        + "\nWATER_DRAW_STOPPED " + json.dumps(dict(monotonic=ends_at, stop_temp_f=105)) + "\n")
                # A Cut-in draw keeps running until the runner stops it at cut-in.
                managed.process.poll.side_effect = lambda: None if event.draw_type == "cut-in" or clock[0] < ends_at else 0
                managed.process.returncode = 0
                return managed

            def compile_schedule(*unused, **kwargs):
                args.cta_schedule.write_text("fixture")

            def mock(name, **kwargs):
                return stack.enter_context(patch("software.conformance_test_runner." + name, **kwargs))

            mock("sys.platform", new="linux")
            mock("time.monotonic", side_effect=lambda: clock[0])
            mock("time.sleep", side_effect=sleep)
            mock("utc_now", side_effect=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=clock[0]))
            mock("socket.gethostname", return_value="WH-station1")
            mock("DEFAULT_EQUIPMENT_DIRECTORY", new=root)
            mock("_create_run_directory", return_value=root)
            mock("_archive_station_equipment", return_value=equipment)
            mock("_archive_station_calibration", return_value=None)
            mock("compile_cta_schedule", side_effect=compile_schedule)
            mock("wait_for_power_ready")
            monitor = Mock()
            monitor.process.poll.return_value = None
            mock("start_process", return_value=monitor)
            mock("_launch_water_draw", side_effect=launch)
            mock("CtaEventReader").return_value.read_new.side_effect = states
            mock("PowerCsvReader").return_value.read_new.side_effect = power
            mock("ProgressReporter")
            mock("_write_gui_stage")
            mock("stop_process")
            mock("generate_final_outputs")
            logger = mock("RunEventLogger").return_value
            runner.run_hardware_test(args, events, canonical_schedule=source)
            self.stop_temps = stop_temps
            return launched, logger.record.call_args_list

    @staticmethod
    def release_details(calls):
        return [call.kwargs["details"] for call in calls if call.args[:2] == ("draw_release", "released")]

    def test_automatic_reset_repeat_and_ge_from_valve_open(self):
        def current(t):
            if 200 <= t < 400 or 600 <= t < 700 or 1050 <= t < 1300:
                return 18
            if 1300 <= t < 1500 or 1700 <= t < 2000:
                return 2
            return 0.25

        launched, calls = self.simulate(current, state_at=lambda t: int(t >= 200),
            cut_in_first=True, automatic=True, draw_seconds={"water_draw_2": 100, "water_draw_auto_fhr_2": 100,
                                                          "water_draw_auto_fhr_3": 100, "water_draw_auto_fhr_final": 40})
        self.assertEqual(launched[1:], [("water_draw_2", 1000), ("water_draw_auto_fhr_2", 1505),
                                       ("water_draw_auto_fhr_3", 2000), ("water_draw_auto_fhr_final", 4602)])
        self.assertEqual(self.stop_temps, {"water_draw_auto_fhr_final": 105})
        self.assertTrue(any(c.args[:2] == ("run_finished", "completed_with_warnings") for c in calls))
        self.assertTrue(any(c.args[0] == "ge_performance" for c in calls))
        self.assertEqual(self.schedule.call_args_list[0].args[1], [b"4602,g,30,auto_fhr_ge,,,"])
        self.assertTrue(self.schedule.call_args_list[-1].kwargs["cancel"])

    def test_heating_precondition_skips_cut_in_then_schedules_shed_and_ge_once(self):
        launched, calls = self.simulate(lambda t: 2 if t < 200 else 0.25,
            state_at=lambda t: int(t < 200), cut_in_first=True, automatic=True, deferred=True,
            draw_seconds={"water_draw_2": 100, "water_draw_auto_fhr_final": 40})
        self.assertEqual(launched, [("water_draw_2", 500), ("water_draw_auto_fhr_final", 4102)])
        self.assertEqual(self.skipped(calls), {"water_draw_1": "already_heating"})
        self.assertEqual(self.schedule.call_count, 2)
        self.assertEqual(self.schedule.call_args_list[0].args[1],
                         [b"502,s,0,shed_1,,,", b"4102,g,30,auto_fhr_ge,,,"])
        self.assertTrue(self.schedule.call_args_list[1].kwargs["cancel"])
        self.assertTrue(any(c.args[0] == "fhr_cta_result" and c.args[1] == "warning" for c in calls))

    def test_automatic_draw_straddling_hour_never_adds_a_final(self):
        launched, _ = self.simulate(lambda t: 2 if 200 <= t < 400 else 0,
            state_at=lambda t: int(t >= 200), cut_in_first=True, automatic=True,
            draw_seconds={"water_draw_2": 3602.05})
        self.assertEqual(launched[1:], [("water_draw_2", 700)])

    def test_next_draw_starts_at_element_cut_out(self):
        def power_at(t):
            if 100 <= t < 400:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at)
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], 400 + CUT_OUT_DEBOUNCE_SECONDS)
        self.assertLess(launched[1][1], 400 + CUT_OUT_DEBOUNCE_SECONDS + 5)
        details = self.release_details(calls)
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["trigger"], "element_cut_out")
        self.assertEqual(details[0]["temperature_condition"], "assumed_not_measured")
        self.assertTrue(any(call.args[:2] == ("fhr_release", "waiting") for call in calls))
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_next_draw_waits_for_compressor_when_element_never_runs(self):
        def power_at(t):
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at)
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], COMPRESSOR_OFF_AT)
        self.assertLess(launched[1][1], COMPRESSOR_OFF_AT + 5)
        self.assertEqual(self.release_details(calls)[0]["trigger"], "compressor_cut_out")

    def test_first_fhr_draw_starts_five_minutes_after_cut_in_recovery_cut_out(self):
        def state_at(t):
            if t < 200 or 1000 <= t < 1400:
                return 0
            return 1 if t < 3000 else 0

        def power_at(t):
            if 1400 <= t < 1700:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if (200 <= t < 1000 or 1700 <= t < 3000) else 0.0

        launched, calls = self.simulate(power_at, state_at=state_at, cut_in_first=True)
        self.assertEqual([item[0] for item in launched], ["precondition", "fhr_1", "fhr_2"])
        self.assertGreaterEqual(launched[1][1], 1000 + runner.FHR_FIRST_DRAW_DELAY_SECONDS)
        self.assertLess(launched[1][1], 1000 + runner.FHR_FIRST_DRAW_DELAY_SECONDS + 5)
        self.assertGreaterEqual(launched[2][1], 1700 + CUT_OUT_DEBOUNCE_SECONDS)
        self.assertLess(launched[2][1], 1700 + CUT_OUT_DEBOUNCE_SECONDS + 5)
        triggers = {call.kwargs["event_id"]: call.kwargs["details"]["trigger"]
                    for call in calls if call.args[:2] == ("draw_release", "released")}
        self.assertEqual(triggers, {"fhr_1": "cut_out_plus_5_min", "fhr_2": "element_cut_out"})
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_heater_without_element_release_waits_for_compressor_cut_out(self):
        def power_at(t):
            if 100 <= t < 400:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at, equipment_extra={"fhr_release_on_element_cut_out": False})
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], COMPRESSOR_OFF_AT)
        self.assertLess(launched[1][1], COMPRESSOR_OFF_AT + 5)
        details = self.release_details(calls)
        self.assertEqual(details[0]["trigger"], "compressor_cut_out")
        self.assertEqual(details[0]["temperature_condition"], "not_applicable")
        self.assertIs(details[0]["fhr_release_on_element_cut_out"], False)
        self.assertTrue(any(call.args[:2] == ("element_cut_out", "observed") for call in calls))


    @staticmethod
    def skipped(calls):
        return {call.kwargs["event_id"]: call.kwargs["details"]["reason"]
                for call in calls if call.args[:2] == ("water_draw_skipped", "skipped")}

    @staticmethod
    def compressor_only(t):
        return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

    def test_final_draw_starts_one_hour_after_first_draw_with_previous_cut_off(self):
        # Compressor cut-out (9000 s) comes after the hour, so fhr 'second' never starts.
        launched, calls = self.simulate(self.compressor_only, final=True,
                                        draw_seconds={"water_draw_1": 900, "final": 60},
                                        cut_offs={"water_draw_1": 107.5})
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "final"])
        self.assertGreaterEqual(launched[1][1], launched[0][1] + 3600)
        self.assertLess(launched[1][1], launched[0][1] + 3600 + 5)
        self.assertEqual(self.stop_temps, {"final": 107.5})
        self.assertEqual(self.skipped(calls), {"second": "fhr_one_hour_reached"})
        self.assertTrue(any(call.args[:2] == ("fhr_release", "cancelled") for call in calls))
        # The test ends as soon as the final draw ends (no recovery wait).
        end = next(call for call in calls if call.args[:2] == ("dependent_test_end", "triggered"))
        self.assertEqual(end.kwargs["details"]["reason"], "fhr_one_hour_end")
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))
        self.assertFalse(any(call.args[0] == "draw_recovery" for call in calls))

    def test_draw_running_at_one_hour_is_the_last_draw(self):
        def power_at(t):
            if 1000 <= t < 1300:
                return ELEMENT_WATTS
            return self.compressor_only(t)

        # 'second' starts at element cut-out (~1305 s) and is still running at 3600 s.
        launched, calls = self.simulate(power_at, final=True,
                                        draw_seconds={"water_draw_1": 900, "second": 2400},
                                        cut_offs={"water_draw_1": 107.5, "second": 105.0})
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertTrue(any(call.args[:2] == ("fhr_one_hour", "draw_in_progress") for call in calls))
        self.assertEqual(self.skipped(calls), {"final": "fhr_draw_in_progress_at_one_hour"})
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_final_draw_waits_for_one_hour_after_last_fhr_temp_drop(self):
        # Cut-in -> fhr_1 -> fhr_2 -> final; both FHR draws finish before the hour.
        def state_at(t):
            if t < 200 or 1000 <= t < 1400:
                return 0
            return 1 if t < 1800 else 0

        def power_at(t):
            return COMPRESSOR_WATTS if (200 <= t < 1000 or 1400 <= t < 1800) else 0.0

        launched, calls = self.simulate(power_at, state_at=state_at, cut_in_first=True, final=True,
                                        draw_seconds={"fhr_1": 300, "fhr_2": 300},
                                        cut_offs={"fhr_1": 108.0, "fhr_2": 104.0})
        self.assertEqual([item[0] for item in launched], ["precondition", "fhr_1", "fhr_2", "final"])
        self.assertGreaterEqual(launched[3][1], launched[1][1] + 3600)
        self.assertLess(launched[3][1], launched[1][1] + 3600 + 5)
        self.assertEqual(self.stop_temps, {"final": 104.0})
        self.assertTrue(any(call.args[:2] == ("fhr_final_draw", "waiting") for call in calls))
        self.assertFalse(any(call.args[0] == "draw_recovery" for call in calls))

    def test_final_draw_still_runs_when_heater_never_heats_after_a_draw(self):
        launched, calls = self.simulate(lambda t: 0.0, state_at=lambda t: 0, final=True,
                                        draw_seconds={"water_draw_1": 900}, cut_offs={"water_draw_1": 107.5})
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "final"])
        self.assertTrue(any(call.args[:2] == ("fhr_release", "no_heating") for call in calls))
        self.assertGreaterEqual(launched[1][1], 3600)

    def test_missing_previous_cutoff_fails_the_run(self):
        with self.assertRaisesRegex(RuntimeError, "previous cutoff"):
            self.simulate(self.compressor_only, final=True, draw_seconds={"water_draw_1": 900})


if __name__ == "__main__":
    unittest.main()
