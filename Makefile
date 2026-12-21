PYTHON ?= python3
CTA_DCS_DIR ?= $(HOME)/cta_2045_controller/dcs
SENSOR_CONFIGURATION ?=
SENSOR_CALIBRATION ?=
SCHEDULE ?=
FOLDER ?=
HEARTBEAT ?= true
HEARTBEAT_FLAG = $(if $(filter false,$(HEARTBEAT)),--disable-outside-communication-heartbeat,)
PREFLIGHT_SCHEDULE_FLAG = $(if $(SCHEDULE),--schedule "$(SCHEDULE)",)
RUNNER_SCHEDULE_FLAG = $(if $(SCHEDULE),--master-schedule "$(SCHEDULE)",)

.PHONY: help test validate schedule-gui schedule-gui-preview report check-heartbeat preflight preflight-water run run-water run-water-configured run-water-calibrated build_cta schedule_cta run_cta test_cta clean_cta clean verify_plot all_plots

help:
	@echo "Water-heater conformance test commands:"
	@echo ""
	@echo "Test workflow:"
	@echo "  make test       Run the hardware-independent automated tests"
	@echo "  make validate   Import and validate the XLSX schedule without hardware"
	@echo "  make preflight  Check CTA, power, I2C, schedule, and station prerequisites"
	@echo "  make run        Run the hardware test without scheduled valve output"
	@echo ""
	@echo "Water-enabled test workflow:"
	@echo "  make preflight-water  Also initialize GPIO17 LOW and require a water draw"
	@echo "  make run-water  Run the hardware test with scheduled valve output enabled"
	@echo "  make run-water-configured SENSOR_CONFIGURATION=<file>  Run with water output and sensor configuration"
	@echo "  make run-water-calibrated SENSOR_CALIBRATION=<file>  Compatibility alias for run-water-configured"
	@echo ""
	@echo "Schedule editor and workflow options:"
	@echo "  make schedule-gui  Start the local schedule editor on 127.0.0.1:5000"
	@echo "  make schedule-gui-preview  Preview the editor off-station (no hardware; separate files)"
	@echo "  SCHEDULE=<csv>  Use a canonical CSV instead of the default XLSX schedule"
	@echo "  HEARTBEAT=false  Use manual CTA outside communication"
	@echo "  make check-heartbeat  Check that HEARTBEAT is true or false"
	@echo ""
	@echo "Reports and plots:"
	@echo "  make report RUN_DIRECTORY=<run-folder>  Regenerate the final report workbook"
	@echo "  make verify_plot FOLDER=<run-folder>  Generate the state verification plot"
	@echo "  make all_plots FOLDER=<run-folder>  Generate verification, phase summary, water/power plots, and event timeline"
	@echo ""
	@echo "Standalone CTA-2045 controller:"
	@echo "  make build_cta  Build the CTA-2045 controller"
	@echo "  make schedule_cta  Create the controller's standalone test schedule"
	@echo "  make run_cta    Build and run the CTA-2045 controller"
	@echo "  make test_cta   Build and run the controller's standalone test"
	@echo "  make clean_cta  Remove the CTA-2045 controller build directory"
	@echo ""
	@echo "Help:"
	@echo "  make help       Show this command menu"

test:
	$(PYTHON) -m unittest discover -s tests -v

validate:
	$(PYTHON) -m software.conformance_test_runner $(RUNNER_SCHEDULE_FLAG)

schedule-gui:
	$(PYTHON) -m software.gui.schedule_gui

schedule-gui-preview:
	$(PYTHON) -m software.gui.schedule_gui --preview

report:
	@test -n "$(RUN_DIRECTORY)" || (echo "RUN_DIRECTORY is required"; exit 2)
	@test -d "$(RUN_DIRECTORY)" || (echo "Run directory not found: $(RUN_DIRECTORY)"; exit 2)
	$(PYTHON) -m software.reporting.conformance_report "$(RUN_DIRECTORY)"

check-heartbeat:
	@test "$(HEARTBEAT)" = "true" -o "$(HEARTBEAT)" = "false" || (echo "HEARTBEAT must be true or false"; exit 2)

preflight: check-heartbeat
	$(PYTHON) -m software.station.hardware_preflight $(PREFLIGHT_SCHEDULE_FLAG) $(HEARTBEAT_FLAG)

preflight-water: check-heartbeat
	$(PYTHON) -m software.station.hardware_preflight --water $(PREFLIGHT_SCHEDULE_FLAG) $(HEARTBEAT_FLAG) $(if $(SENSOR_CONFIGURATION),--sensor-configuration "$(SENSOR_CONFIGURATION)")

run: preflight
	$(PYTHON) -m software.conformance_test_runner --run-hardware $(RUNNER_SCHEDULE_FLAG) $(HEARTBEAT_FLAG)

run-water: preflight-water
	$(PYTHON) -m software.conformance_test_runner --run-hardware --enable-water-output $(RUNNER_SCHEDULE_FLAG) $(HEARTBEAT_FLAG)

run-water-configured:
	@test -n "$(SENSOR_CONFIGURATION)" || (echo "SENSOR_CONFIGURATION is required"; exit 2)
	@test -f "$(SENSOR_CONFIGURATION)" || (echo "Sensor configuration file not found: $(SENSOR_CONFIGURATION)"; exit 2)
	@$(MAKE) preflight-water SENSOR_CONFIGURATION="$(SENSOR_CONFIGURATION)"
	$(PYTHON) -m software.conformance_test_runner --run-hardware --enable-water-output $(RUNNER_SCHEDULE_FLAG) $(HEARTBEAT_FLAG) --sensor-configuration "$(SENSOR_CONFIGURATION)"

# Backward-compatible alias for the earlier target and variable names.
run-water-calibrated:
	@$(MAKE) run-water-configured SENSOR_CONFIGURATION="$(SENSOR_CALIBRATION)"

verify_plot:
	$(PYTHON) -m software.plots.state_verification_plot $(FOLDER)

all_plots:
	$(PYTHON) -m software.plots.state_verification_plot $(FOLDER)
	$(PYTHON) -m software.plots.phase_summary_plot $(FOLDER)
	$(PYTHON) -m software.plots.run_plot_water $(FOLDER)
	$(PYTHON) -m software.reporting.event_timeline $(FOLDER)

build_cta:
	$(MAKE) -C $(CTA_DCS_DIR) controller

schedule_cta:
	$(MAKE) -C $(CTA_DCS_DIR) schedule

run_cta:
	$(MAKE) -C $(CTA_DCS_DIR) run

test_cta:
	$(MAKE) -C $(CTA_DCS_DIR) test

clean_cta:
	$(MAKE) -C $(CTA_DCS_DIR) clean

clean: clean_cta
