/* Shared chart and statistics rendering for the GUI Live and Data pages.
 * Requires uPlot (uplot-1.6.32.iife.min.js) to be loaded first. */
"use strict";

const PACIFIC = "America/Los_Angeles";
const SERIES_NAMES = ["power_w", "operational_state", "energy_take_wh", "hot_temp_f", "cold_temp_f", "ambient_temp_f", "flow_gpm"];
// Same colors as the operational-state band in the PNG plots.
const STATE_COLORS = {0: "#dbe6ef", 1: "#cfe8cf", 2: "#f8d58a", 3: "#b7ddb7", 4: "#efc875", 5: "#dddddd", 6: "#9dcc9d"};
const STATE_NAMES = {
  0: "Idle Normal", 1: "Running Normal", 2: "Running Curtailed", 3: "Running Heightened", 4: "Idle Curtailed",
  5: "SGD Error Condition", 6: "Idle Heightened", 7: "Cycling on", 8: "Cycling off", 9: "Variable Following",
  10: "Variable not following", 11: "Idle, opted out", 12: "Running, opted out", 13: "Running, price stream",
  14: "Idle, price stream",
};
const FHR_RANGE_F = [120, 130];

/* ---------- formatting ---------- */

function fmtTime(t, withDate = false) {
  if (t == null) return "—";
  const options = {timeZone: PACIFIC, hour: "numeric", minute: "2-digit", second: "2-digit"};
  if (withDate) Object.assign(options, {month: "short", day: "numeric"});
  return new Date(t * 1000).toLocaleString("en-US", options);
}

function fmtDuration(seconds) {
  if (seconds == null || !isFinite(seconds)) return "—";
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h} h ${String(m).padStart(2, "0")} min` : m ? `${m} min ${String(r).padStart(2, "0")} s` : `${r} s`;
}

function fmtNum(value, digits, unit = "") {
  if (value == null || !isFinite(value)) return "—";
  return `${Number(value).toFixed(digits)}${unit ? " " + unit : ""}`;
}

function fmtAge(t, now) {
  return t == null ? "" : ` (${fmtDuration(now - t)} ago)`;
}

function label(text) {
  return String(text ?? "").replaceAll("_", " ");
}

/* ---------- DOM helpers (textContent only; no HTML injection) ---------- */

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function tile(title, rows) {
  return el("section", {class: "tile"},
    el("h3", {text: title}),
    el("dl", {}, rows.flatMap(([name, value]) => [el("dt", {text: name}), el("dd", {}, value)])));
}

/* ---------- charts ---------- */

class RunCharts {
  constructor(container) {
    this.container = container;
    this.charts = [];
    this.zoom = null;        // {min, max} while the user is zoomed in
    this.updating = false;   // true while data is being replaced programmatically
    this.syncing = false;    // true while one chart's x range is copied to the others
    this.reset();
    this.build();
    window.addEventListener("resize", () => this.resize());
  }

  reset() {
    this.series = Object.fromEntries(SERIES_NAMES.map(name => [name, []]));
    this.events = [];
    this.zoom = null;
    if (this.charts.length) this.redraw();
  }

  /* Add points returned by /api/live or /api/runs/<name>/data. */
  append(appended) {
    for (const name of SERIES_NAMES) {
      if (appended && appended[name]) this.series[name].push(...appended[name]);
    }
    if (appended && appended.events) this.events.push(...appended.events);
    this.redraw();
  }

  resetZoom() {
    this.zoom = null;
    this.redraw();
  }

  build() {
    this.container.replaceChildren();
    const common = (title, height) => {
      const box = el("div", {class: "chart"}, el("h3", {text: title}));
      this.container.append(box);
      return {box, height};
    };
    const timeSeries = {
      label: "Time",
      value: (u, v) => (v == null ? "—" : fmtTime(v, true)),
    };
    const axisX = {space: 80};
    // Every chart reserves the same right-hand axis width as the water chart's
    // GPM axis, so one time lines up vertically across all three charts.
    const rightSpacer = scale => ({scale, side: 1, size: 60, grid: {show: false}, ticks: {show: false},
                                   values: () => []});
    const hooks = (extraDraw = []) => ({
      draw: [...extraDraw, u => this.drawEvents(u)],
      setScale: [(u, key) => this.onScale(u, key)],
    });
    const options = (height, series, axes, draw) => ({
      width: Math.max(320, this.container.clientWidth),
      height,
      tzDate: ts => uPlot.tzDate(new Date(ts * 1e3), PACIFIC),
      cursor: {sync: {key: "run-charts"}, drag: {x: true, y: false}},
      scales: {
        x: {time: true},
        // Leave room below zero for the operational-state band so it never covers
        // low power such as the compressor.
        kw: {range: (u, min, max) => {
          const top = Math.max(max, 1) * 1.05;
          return [-top * 0.1, top];
        }},
      },
      series: [timeSeries, ...series],
      axes: [axisX, ...axes],
      hooks: hooks(draw),
    });

    const power = common("Power and operational state", 260);
    this.powerChart = new uPlot(options(power.height, [
      {label: "Real power", stroke: "red", fill: "rgba(255,0,0,0.12)", width: 1.2, scale: "kw",
       paths: uPlot.paths.stepped({align: 1}), value: (u, v) => fmtNum(v, 3, "kW")},
    ], [
      {scale: "kw", label: "kW", size: 60, values: (u, splits) => splits.map(v => (v < 0 ? "" : v))},
      rightSpacer("kw"),
    ], [u => this.drawStates(u)]), [[], []], power.box);
    power.box.append(this.stateLegend());

    const water = common("Water draws (recorded only while water is drawn)", 260);
    this.waterChart = new uPlot(options(water.height, [
      {label: "Outlet", stroke: "#1a7f37", width: 1.3, scale: "f", value: (u, v) => fmtNum(v, 1, "°F")},
      {label: "Inlet", stroke: "#0969da", width: 1, scale: "f", value: (u, v) => fmtNum(v, 1, "°F")},
      {label: "Ambient", stroke: "#8b949e", width: 1, scale: "f", value: (u, v) => fmtNum(v, 1, "°F")},
      {label: "Flow", stroke: "#5aa0d8", width: 1, scale: "gpm", value: (u, v) => fmtNum(v, 2, "GPM")},
    ], [
      {scale: "f", label: "°F", size: 60},
      {scale: "gpm", label: "GPM", side: 1, size: 60, grid: {show: false}},
    ]), [[], [], [], [], []], water.box);

    const energy = common("EnergyTake (reported by the water heater)", 200);
    this.energyChart = new uPlot(options(energy.height, [
      {label: "EnergyTake", stroke: "green", width: 1.5, scale: "kwh",
       paths: uPlot.paths.stepped({align: 1}), value: (u, v) => fmtNum(v, 3, "kWh")},
    ], [{scale: "kwh", label: "kWh", size: 60}, rightSpacer("kwh")]), [[], []], energy.box);

    this.charts = [this.powerChart, this.waterChart, this.energyChart];
  }

  stateLegend() {
    const keys = Object.entries(STATE_COLORS).map(([code, color]) =>
      el("span", {class: "legend-key"}, el("i", {style: `background:${color}`}), STATE_NAMES[code]));
    return el("div", {class: "muted"}, "Operational state band: ", keys);
  }

  chartData() {
    const xs = points => points.map(p => p[0]);
    const ys = (points, scale = 1) => points.map(p => (p[1] == null ? null : p[1] / scale));
    const water = this.series.hot_temp_f;
    return [
      [xs(this.series.power_w), ys(this.series.power_w, 1000)],
      [xs(water), ys(water), ys(this.series.cold_temp_f), ys(this.series.ambient_temp_f), ys(this.series.flow_gpm)],
      [xs(this.series.energy_take_wh), ys(this.series.energy_take_wh, 1000)],
    ];
  }

  /* Earliest and latest time across all series, so the charts share one x range. */
  timeRange() {
    let min = Infinity, max = -Infinity;
    for (const points of Object.values(this.series)) {
      if (!points.length) continue;
      min = Math.min(min, points[0][0]);
      max = Math.max(max, points[points.length - 1][0]);
    }
    return min <= max ? {min, max} : null;
  }

  redraw() {
    const data = this.chartData();
    const range = this.zoom || this.timeRange();
    this.updating = true;
    this.charts.forEach((chart, index) => {
      chart.setData(data[index], false);
      if (range) chart.setScale("x", range);
    });
    this.updating = false;
  }

  onScale(u, key) {
    if (key !== "x" || this.syncing) return;
    if (!this.updating) {
      // A user drag-zoom or double-click reset.
      const full = this.timeRange();
      const {min, max} = u.scales.x;
      this.zoom = full && (min > full.min + 1 || max < full.max - 1) ? {min, max} : null;
    }
    this.syncing = true;
    for (const other of this.charts) {
      if (other !== u) other.setScale("x", {min: u.scales.x.min, max: u.scales.x.max});
    }
    this.syncing = false;
  }

  resize() {
    const width = Math.max(320, this.container.clientWidth);
    for (const chart of this.charts) chart.setSize({width, height: chart.height});
  }

  drawStates(u) {
    const states = this.series.operational_state;
    if (!states.length) return;
    const {left, width} = u.bbox;
    // The band fills the space between the bottom of the plot and zero watts.
    const bandTop = u.valToPos(0, "kw", true) + devicePixelRatio;
    const bandBottom = u.valToPos(u.scales.kw.min, "kw", true);
    const band = bandBottom - bandTop;
    if (band <= 0) return;
    const range = this.timeRange();
    const ctx = u.ctx;
    ctx.save();
    for (let i = 0; i < states.length; i++) {
      const start = states[i][0];
      const end = i + 1 < states.length ? states[i + 1][0] : range.max;
      const x0 = Math.max(left, u.valToPos(start, "x", true));
      const x1 = Math.min(left + width, u.valToPos(end, "x", true));
      if (x1 <= x0) continue;
      ctx.fillStyle = STATE_COLORS[states[i][1]] || "#dddddd";
      ctx.fillRect(x0, bandTop, x1 - x0, band);
    }
    ctx.restore();
  }

  drawEvents(u) {
    const {left, top, width, height} = u.bbox;
    const ctx = u.ctx;
    ctx.save();
    ctx.lineWidth = devicePixelRatio;
    ctx.setLineDash([4 * devicePixelRatio, 4 * devicePixelRatio]);
    for (const event of this.events) {
      const x = u.valToPos(event.t, "x", true);
      if (x < left || x > left + width) continue;
      ctx.strokeStyle = event.source === "cta" ? "#d97706" : "#6b7280";
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, top + height);
      ctx.stroke();
    }
    ctx.restore();
  }
}

/* ---------- statistics ---------- */

function releaseText(draw) {
  const release = draw.release;
  if (!release || !release.trigger) return "—";
  const text = label(release.trigger);
  if (release.trigger === "fhr_one_hour") {
    return draw.cut_off_f == null ? text : `${text}; ${draw.credit_only ? "credit threshold" : "stop at"} ${fmtNum(draw.cut_off_f, 1, "°F")}`;
  }
  if (release.trigger !== "element_cut_out") return text;
  const peak = draw.early_outlet_peak_f;
  if (peak == null) return `${text}; outlet not yet measured`;
  const inRange = peak >= FHR_RANGE_F[0] && peak <= FHR_RANGE_F[1];
  return el("span", {}, `${text}; early outlet `,
    el("span", {class: inRange ? "in-range" : "out-of-range",
                text: `${fmtNum(peak, 1, "°F")} (${inRange ? "in range" : "OUT OF RANGE"})`}));
}

function renderTiles(container, stats, {live, now}) {
  const heater = stats.heater;
  const state = heater.operational_state;
  const power = heater.power;
  const draw = stats.active_draw;
  const tiles = [
    tile("Heater", [
      ["OpState", state ? `${state.code}: ${state.name}${live ? fmtAge(state.t, now) : ""}` : "—"],
      ["Power", power ? el("span", {}, el("span", {class: "big", text: fmtNum(power.watts, 0, "W")}),
        ` ${label(power.source)}${live ? fmtAge(power.t, now) : ""}`) : "—"],
    ]),
    tile("Energy", [
      ["Used since start", fmtNum(heater.energy_used_kwh, 2, "kWh")],
      ["EnergyTake", heater.energy_take_wh ? fmtNum(heater.energy_take_wh.wh / 1000, 3, "kWh") : "—"],
    ]),
  ];
  if (stats.fhr?.mode) {
    const fhr = stats.fhr;
    const at = stats.finished?.t ?? now;
    const draws = stats.draws.filter(d => ["temp drop", "fhr final"].includes(d.draw_type));
    const volume = draws.reduce((sum, d) => sum + (d.volume_gal || 0), 0);
    tiles.push(tile("First hour rating", [
      ["Heating", label(fhr.mode)],
      ...(fhr.command ? [["First draw CTA", fhr.command + " (" + label(fhr.command_status) + ")"]] : []),
      ["Observation left", fhr.deadline ? fmtDuration(Math.max(0, fhr.deadline - at)) : "Preconditioning"],
      ["Next draw", fhr.release_at ? fmtDuration(Math.max(0, fhr.release_at - at)) : "-"],
      ["Draws / measured", `${draws.length} / ${fmtNum(volume, 2, "gal")}`],
      ["Grid Emergency", fhr.ge || "-"],
    ]));
  }
  if (live) {
    tiles.push(tile("Current draw", draw ? [
      ["Draw", `${draw.event_id} (${label(draw.draw_type) || "volume"})`],
      ["Running for", fmtDuration(now - draw.start)],
      ["Volume", fmtNum(draw.volume_gal, 2, "gal")],
      ["Flow", fmtNum(draw.last_flow_gpm, 2, "GPM")],
      ["Reference peak", fmtNum(draw.t_max_f, 1, "°F")],
      ["Cutoff", fmtNum(draw.peak_cutoff, 1, "°F")],
      ["Outlet", fmtNum(draw.last_hot_f, 1, "°F")],
    ] : [["Valve", "closed"]]));
  }
  const cta = stats.cta;
  tiles.push(tile("CTA-2045", [
    ["Last command", cta.last_command
      ? `${label(cta.last_command.command)}: ${cta.last_command.result} at ${fmtTime(cta.last_command.t)}` : "—"],
    ["Outside comm.", cta.last_outside_communication
      ? `${cta.last_outside_communication.result} at ${fmtTime(cta.last_outside_communication.t)}` : "—"],
    ["Commands / link NAKs", `${cta.commands} / ${cta.link_naks}`],
  ]));
  container.replaceChildren(...tiles);
}

function renderDraws(tbody, draws) {
  tbody.replaceChildren(...draws.map(draw => el("tr", {},
    el("td", {text: draw.event_id}),
    el("td", {text: label(draw.draw_type) || "—"}),
    el("td", {text: fmtTime(draw.start, true)}),
    el("td", {text: fmtDuration(draw.duration_seconds)}),
    // DOE FHR final draw with no outlet reading above the cut-off in 30 s: V* = 0.
    el("td", {text: draw.final_credit === false
      ? `0 (no credit; drew ${fmtNum(draw.volume_gal, 2, "gal")})` : fmtNum(draw.volume_gal, 2, "gal")}),
    el("td", {text: fmtNum(draw.t_max_f, 1, "°F")}),
    el("td", {text: fmtNum(draw.t_min_f, 1, "°F")}),
    el("td", {text: fmtNum(draw.t_del_f, 1, "°F")}),
    el("td", {text: fmtNum(draw.inlet_avg_f, 1, "°F")}),
    el("td", {text: label(draw.stop_reason) || (draw.end ? draw.result : "drawing")}),
    el("td", {}, releaseText(draw)),
  )));
}

function renderEvents(list, events, limit = 200) {
  const recent = [...events].sort((a, b) => a.t - b.t).slice(-limit).reverse();
  list.replaceChildren(...recent.map(event =>
    el("li", {}, el("time", {text: fmtTime(event.t, true)}),
      `${event.event_id ? event.event_id + " " : ""}${event.label}`)));
}

/* ---------- navigation ---------- */

/* Show the Live link only while a test is running. Uses /api/live/status,
 * which does not keep an idle GUI alive. */
function setupNav(nav) {
  const live = nav.querySelector("[data-page=live]");
  async function refresh() {
    try {
      const response = await fetch("/api/live/status", {cache: "no-store"});
      const status = await response.json();
      live.hidden = !status.active && !live.classList.contains("current");
      live.classList.toggle("live", Boolean(status.active));
    } catch (_) { /* keep the current state */ }
  }
  refresh();
  setInterval(refresh, 15000);
}
