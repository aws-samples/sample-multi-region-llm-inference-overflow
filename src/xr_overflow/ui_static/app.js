// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved. SPDX-License-Identifier: MIT-0
// Read-only dashboard. Every value from the server is inserted with textContent, never as HTML.
"use strict";

const REFRESH_MS = 20000;
const COLORS = ["#2563eb", "#0f766e", "#7c3aed", "#d97706", "#be185d", "#4d7c0f", "#0891b2", "#475569"];
const SVG = "http://www.w3.org/2000/svg";

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "style") Object.assign(node.style, v);
    else node.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

// ---------------------------------------------------------------- time zone (remembered in localStorage)
// "local" = the browser's zone. Every time on the page goes through fmtTime / fmtDateTime.
const BROWSER_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
let TZ = localStorage.getItem("xr_tz") || "local";
const tzName = () => (TZ === "local" ? BROWSER_TZ : TZ);
const FORMATS = {};
function formatter(kind) {
  const key = `${tzName()}|${kind}`;
  if (!FORMATS[key]) {
    const opts = { timeZone: tzName(), hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" };
    if (kind === "date") Object.assign(opts, { year: "numeric", month: "2-digit", day: "2-digit" });
    if (kind === "zone") Object.assign(opts, { timeZoneName: "short" });
    try { FORMATS[key] = new Intl.DateTimeFormat("en-CA", opts); } catch (e) { TZ = "UTC"; return formatter(kind); }
  }
  return FORMATS[key];
}
function parts(t, kind) {
  const p = {};
  for (const x of formatter(kind).formatToParts(new Date(t * 1000))) p[x.type] = x.value;
  if (p.hour === "24") p.hour = "00";
  return p;
}
const fmtTime = (t) => { if (!t) return "-"; const p = parts(t, "time"); return `${p.hour}:${p.minute}:${p.second}`; };
const fmtDateTime = (t) => {
  if (!t) return "-";
  const p = parts(t, "date");
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
};
// One line per zone group, each backed by a real zone so daylight saving time is applied and the
// offset shown is today's. Places on one line share the same rules all year (checked against tzdata).
const ZONES = [
  ["Etc/GMT+12", "International Date Line West"], ["Pacific/Pago_Pago", "American Samoa, Midway"],
  ["Pacific/Honolulu", "Hawaii"], ["America/Anchorage", "Alaska"],
  ["America/Los_Angeles", "Pacific Time: Los Angeles, San Francisco, Seattle, Vancouver"],
  ["America/Denver", "Mountain Time: Denver, Salt Lake City, Calgary"],
  ["America/Chicago", "Central Time: Chicago, Dallas, Winnipeg"],
  ["America/New_York", "Eastern Time: New York, Washington, Toronto"],
  ["America/Halifax", "Atlantic Time: Halifax, Bermuda"], ["America/Sao_Paulo", "São Paulo, Buenos Aires, Montevideo"],
  ["Atlantic/South_Georgia", "Mid-Atlantic, South Georgia"], ["Atlantic/Azores", "Azores"], ["Atlantic/Cape_Verde", "Cape Verde"],
  ["Europe/London", "London, Dublin, Lisbon"], ["Europe/Paris", "Amsterdam, Berlin, Paris, Rome, Zurich, Stockholm"],
  ["Europe/Athens", "Athens, Bucharest, Helsinki, Kyiv"], ["Europe/Istanbul", "Istanbul, Moscow, Riyadh, Nairobi"],
  ["Asia/Tehran", "Tehran"], ["Asia/Dubai", "Abu Dhabi, Dubai, Baku"], ["Asia/Kabul", "Kabul"],
  ["Asia/Karachi", "Karachi, Tashkent, Almaty"], ["Asia/Kolkata", "Mumbai, New Delhi, Bengaluru, Colombo"],
  ["Asia/Kathmandu", "Kathmandu"], ["Asia/Dhaka", "Dhaka, Bishkek"], ["Asia/Yangon", "Yangon"],
  ["Asia/Bangkok", "Bangkok, Hanoi, Jakarta"], ["Asia/Singapore", "Singapore, Beijing, Hong Kong, Taipei, Perth"],
  ["Asia/Tokyo", "Tokyo, Osaka, Seoul"], ["Australia/Darwin", "Darwin"], ["Australia/Adelaide", "Adelaide"],
  ["Australia/Brisbane", "Brisbane, Guam, Port Moresby"], ["Australia/Sydney", "Sydney, Melbourne, Canberra, Hobart"],
  ["Pacific/Noumea", "Solomon Islands, New Caledonia"], ["Pacific/Fiji", "Fiji, Marshall Islands, Kamchatka"],
  ["Pacific/Auckland", "Auckland, Wellington"], ["Pacific/Tongatapu", "Nuku'alofa, Samoa"],
  ["Pacific/Kiritimati", "Kiritimati"],
];

function offsetMinutes(zone, t = Date.now()) {
  try {
    const name = new Intl.DateTimeFormat("en-US", { timeZone: zone, timeZoneName: "longOffset" })
      .formatToParts(new Date(t)).find((x) => x.type === "timeZoneName").value;  // "GMT+05:30" or "GMT"
    const m = name.match(/GMT([+-])(\d{1,2}):?(\d{2})?/);
    return m ? (m[1] === "-" ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3] || 0)) : 0;
  } catch (e) { return null; }
}
function fmtOffset(min) {
  const sign = min < 0 ? "-" : "+", a = Math.abs(min);
  return `UTC${sign}${String(Math.floor(a / 60)).padStart(2, "0")}:${String(a % 60).padStart(2, "0")}`;
}
// The label next to every time: the zone's name for the browser zone or UTC, the offset otherwise.
const tzLabel = () => (TZ === "UTC" ? "UTC" : TZ === "local" ? BROWSER_TZ : fmtOffset(offsetMinutes(TZ) || 0));

function initTimeZone() {
  const sel = document.getElementById("tz");
  const known = ZONES.filter(([z]) => offsetMinutes(z) !== null)
    .map(([z, cities]) => [z, offsetMinutes(z), cities]).sort((a, b) => a[1] - b[1]);
  const options = [
    el("option", { value: "local" }, `Browser: (${fmtOffset(offsetMinutes(BROWSER_TZ) || 0)}) ${BROWSER_TZ}`),
    el("option", { value: "UTC" }, "(UTC) Coordinated Universal Time"),
    ...known.map(([z, off, cities]) => el("option", { value: z }, `(${fmtOffset(off)}) ${cities}`)),
  ];
  // A zone stored by an earlier version (any IANA name) stays selectable.
  if (!["local", "UTC", ...known.map((k) => k[0])].includes(TZ) && offsetMinutes(TZ) !== null) {
    options.push(el("option", { value: TZ }, `(${fmtOffset(offsetMinutes(TZ))}) ${TZ}`));
  } else if (offsetMinutes(TZ) === null && TZ !== "local") {
    TZ = "local";
  }
  sel.replaceChildren(...options);
  sel.value = TZ;
  sel.addEventListener("change", () => {
    TZ = sel.value;
    localStorage.setItem("xr_tz", TZ);
    if (LAST) render(LAST);
  });
}
const fmtAge = (s) => (s === null || s === undefined ? "never" : s < 120 ? `${Math.round(s)} s` :
  s < 7200 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);
const pct = (x) => `${Math.round(x * 100)}%`;
const num = (x, d = 2) => (x === null || x === undefined ? "-" : Number(x).toFixed(d));

function regionColors(workload) {
  const m = {};
  workload.regions.forEach((r, i) => { m[r.region] = COLORS[i % COLORS.length]; });
  return m;
}

// ---------------------------------------------------------------- hover explanations
// Every [data-tip] element shows its explanation in one floating box (text only, never HTML).
const TIPS = {
  phase: "The controller's state for this workload. CLOSED: all traffic goes home. HUNTING: home is short of capacity; the controller pre-warms or creates fallbacks while traffic still goes home. SPILLING: a fallback serves and receives part (or, if home is down, all) of the traffic. DRAINING: home is healthy again; traffic is back home and the overflow keeps its capacity for drain_minutes before it is released.",
  freshness: "Time since the controller last wrote this workload's state item (it writes every poll, once a minute). Routers ignore an item older than 300 s and send 100% of traffic home, so a red value usually means the controller is stopped or failing.",
  homeUtil: "Demand divided by home capacity. Demand = concurrent requests on home plus on the overflow (from SageMaker's 10-second concurrency metric). Capacity = running copies x per_copy_capacity. At prewarm_at the controller starts hunting; above spill_at the overflow share becomes 1 - spill_at / utilization, but at most the overflow's part of the total capacity (so a small overflow is not loaded more than home); the spill closes once it stays below close_at for clean_windows polls.",
  totalUtil: "Demand divided by the capacity of home plus every overflow Region. While this stays at or above prewarm_at, the controller grows the newest on-demand overflow by one instance and, independently, hunts one more Region (up to max_overflow_regions). Below close_at it removes capacity, newest first.",
  share: "Fraction of requests routers send away from home right now: 1 minus home's weight.",
  overflowRegions: "Regions serving overflow now, out of max_overflow_regions. Hunting shows a Region being created or pre-warmed to join.",
  next: "What the controller would do if it ran now: its own step() function, run on a copy of the stored state with the observations on this page. Nothing is applied.",
  traffic: "The routing weights in the state item. Routers in every Region read them (from the table replica) and split requests accordingly.",
  load: "Utilization gauges on a 0 to 1.5 scale. The marks are the saturation thresholds from the configuration.",
  markClose: "close_at: the spill closes (and extra capacity is removed) only below this utilization.",
  markPrewarm: "prewarm_at: at this utilization the controller starts hunting, while all traffic still goes home.",
  markSpill: "spill_at: above this utilization traffic moves to the overflow.",
  state: "Details of the current spill, from the stored state.",
  firstOverflow: "The Region that started the spill. It is closed by the normal DRAINING path, never removed early.",
  extras: "Additional Regions that joined the spill because demand exceeded home plus the first overflow (needs max_overflow_regions > 1).",
  hunting: "Regions being created (on-demand) or pre-warmed (cold) right now. The first to serve joins the spill; the others are released.",
  growing: "An instance-count increase the controller requested on an on-demand overflow, with the target count and when it was asked.",
  blocked: "Regions where growth failed (refused, rolled back, or no capacity) or timed out. They are not grown again until the time shown (hunt_timeout_minutes); hunting other Regions goes on.",
  retiring: "Extra Regions taken out of the spill: weight 0, released after drain_minutes.",
  homeDown: "Home has served before and has had no running capacity for down_minutes: the overflow gets 100% of traffic.",
  homeUnhealthy: "Home is up but failing ([workloads.health]: error rate or latency over its window): the overflow gets all traffic but the probe share.",
  lastFailure: "The last instance-count increase that did not deliver, with SageMaker's reason.",
  regions: "Every configured Region's endpoint, as the controller sees it on this poll.",
  colRegion: "Region and its role: home, warm (always running), cold (inference component at 0 copies, pre-warmed on demand) or on-demand (created when needed, deleted afterwards).",
  colEndpoint: "SageMaker endpoint name, and the inference component if the model runs in one.",
  colStatus: "serving: in service with running capacity, the right model version tag, not Failed. creating: being created. not created: an on-demand endpoint that does not exist now, which is normal outside a spill (the controller creates it when needed). not found: a home, warm or cold endpoint that should exist but does not. Flags below explain anything unusual, including the endpoint's last failure reason.",
  colCount: "Running copies (inference component) or instances (variant), and how many are wanted.",
  callerNetworks: "How callers in a VPC without internet access reach every Region's SageMaker Runtime API ([[caller_networks]]). The router's endpoint URLs come from the stacks' EndpointUrl outputs and are set on the callers, not here.",
  netPrivate: "An interface endpoint per Region in a small VPC on your Transit Gateway; the router uses its own DNS name (XR_ENDPOINT_URLS), no Route 53 zone.",
  netNat: "Outbound through your NAT gateway; a Network Firewall rule group allows only these host names.",
  colNetwork: "Network of the model containers the controller creates here: the Region's VPC from the blueprint (subnets, security groups) and network isolation. Callers invoke through the Regional SageMaker API either way.",
  colNetworkOwned: "You create this endpoint, so its network (VpcConfig, isolation) is set on your model and is not in this config.",
  colType: "Instance type currently running. With an Instance Pool, the types that have running instances. EKS and HyperPod: also how many copies run on on-demand, spot or reserved capacity, and the configured Spot share. With a capacity reservation (EC2 for EKS, ML for a SageMaker endpoint): how many of its instances are in use, by anyone; a full reservation means the next copy comes from on-demand (or fails, for a SageMaker endpoint pinned to it).",
  colConc: "Concurrent requests per copy, window average of SageMaker's 10-second ConcurrentRequestsPerCopy / ConcurrentRequestsPerModel. Includes requests waiting in the container.",
  colCap: "Concurrent requests this Region serves well: running copies x per_copy_capacity (or the per-instance-type value).",
  colWeight: "Share of requests routers send to this Region.",
  trends: "Time series from CloudWatch: the controller's metrics (namespace XrOverflow), the routers' metrics (XrOverflow/Router) if callers publish them, and SageMaker's ModelLatency. Hover over a chart to read every series at that time. The range is remembered in this browser.",
  demandCapacity: "Concurrent requests in flight across home and overflow (demand), against what home alone and home plus overflow serve well (running copies x per_copy_capacity). Demand above the home line is what the overflow absorbs.",
  running: "Running copies (inference component) or instances (variant) per Region, stacked. Shows the overflow joining, growing and shrinking newest first.",
  latency: "End-to-end request latency as callers see it (router RequestLatency), p90 per Region where requests were served. This is what the overflow exists to protect.",
  modelLatency: "SageMaker ModelLatency p90 per Region: time inside the container, without network or queueing in the router. Turn on router metrics for latency as callers see it.",
  queue: "EKS and HyperPod Regions: requests running plus waiting inside vLLM, summed over the model's pods (the gauges the controller's saturation signal reads). Flat at the running limit with a growing waiting line means the model sheds; the controller's utilization is this divided by capacity.",
  ttfb: "Time to first byte as callers see it (router TimeToFirstByte), p90 per Region: for streamed responses, how long before the first token arrived.",
  decisions: "Every action the controller took for this workload and every action that failed, from its CloudWatch log group. The list scrolls after 10 rows. Load earlier searches back up to 7 days per click (logs are kept 30 days).",
  fallbackOrder: "Fallbacks are tried in this order (the order of the endpoint tables in the config, after home). hunt_parallelism Regions are tried at once.",
  colTypes: "Instance types for on-demand endpoints, in priority order. More than one makes an Instance Pool: SageMaker tries them in order and may mix them.",
  blueprint: "How the controller creates an on-demand endpoint. {region} is replaced by the fallback's Region.",
  saturation: "How demand is compared with capacity.",
  trigger: "An optional CloudWatch metric on home: past its threshold for stall_minutes, it counts as a stall and starts a hunt.",
  settings: "Every tunable, after defaults, [defaults], XR_DEFAULT_* environment variables and workload values are applied.",
};
const SETTING_TIPS = {
  stall_minutes: "Home Desired > Current (or the trigger metric past its threshold) for this long opens a hunt.",
  hunt_parallelism: "Fallback Regions created or pre-warmed at the same time in one hunting batch.",
  hunt_timeout_minutes: "A hunting batch with no serving Region is abandoned after this and the next batch is tried. Also how long a failed growth is blocked.",
  ramp: "Overflow share steps, one per poll while home stays stalled (only without the saturation signal).",
  cooldown_minutes: "Minimum time a spill stays open.",
  clean_windows: "Consecutive healthy (or quiet) polls required before closing, standing down a hunt, or removing capacity.",
  drain_minutes: "Overflow capacity is kept this long after its weight drops to 0, then released.",
  ice_lookback_minutes: "Failed scaling activities younger than this count as capacity or quota failures.",
  down_minutes: "A home that served before with no running capacity for this long is down: 100% to the overflow.",
  unobservable_minutes: "If > 0, a home that cannot be observed for this long counts as down. 0 = never.",
  max_overflow_regions: "With the saturation signal: how many Regions may serve overflow at once.",
  grow_timeout_minutes: "Backstop: an instance-count increase still not running after this long counts as failed.",
};
const SAT_TIPS = {
  per_copy_capacity: "Concurrent requests one copy serves before latency rises. The most model-dependent setting: measure it with python -m xr_overflow.capacity.",
  prewarm_at: TIPS.markPrewarm, spill_at: TIPS.markSpill, close_at: TIPS.markClose,
  window_seconds: "Utilization is the average of the 10-second datapoints over this window.",
  max_share: "Most traffic the overflow may get while home still serves.",
  max_step: "Most the overflow share may change per poll.",
  by_type: "Capacity per instance type where it differs from per_copy_capacity.",
};
const BP_TIPS = {
  image: "Container image; {region} is replaced so the image is pulled in the endpoint's Region.",
  model_data: "S3 prefix with uncompressed model files; {region} picks a bucket in the same Region.",
  execution_role_arn: "Role SageMaker uses to pull the image and read the model files.",
  instance_types: TIPS.colTypes,
  inference_ami_version: "Inference AMI, required by CUDA 13 images.",
  provision_timeout_seconds: "How long SageMaker searches for an instance before a create (or an increase) fails.",
  startup_timeout_seconds: "Model download and container health-check timeout.",
  max_instances: "Most instances an on-demand overflow may grow to.",
  scaling_metric: "If set, Application Auto Scaling sizes the overflow with this metric and the controller does not grow it itself.",
  scaling_target: "Target value for scaling_metric.",
  environment_keys: "Container environment variables (names only: values can hold tokens).",
  vpc: "Subnets and security groups the containers of each Region's on-demand endpoint use (CreateModel VpcConfig). A VPC belongs to one Region.",
  network_isolation: "CreateModel EnableNetworkIsolation: the container has no network access.",
};

const tip = (node, text) => { if (text) { node.dataset.tip = text; node.tabIndex = 0; node.classList.add("has-tip"); } return node; };
const tipBox = el("div", { id: "tip", role: "tooltip", hidden: true });
document.body.append(tipBox);
function showTip(target) {
  tipBox.textContent = target.dataset.tip;
  tipBox.hidden = false;
  const r = target.getBoundingClientRect(), b = tipBox.getBoundingClientRect();
  let x = Math.min(Math.max(8, r.left), window.innerWidth - b.width - 8);
  let y = r.bottom + 8;
  if (y + b.height > window.innerHeight - 8) y = Math.max(8, r.top - b.height - 8);
  tipBox.style.left = `${x}px`;
  tipBox.style.top = `${y}px`;
}
const hideTip = () => { tipBox.hidden = true; };
for (const [on, off] of [["mouseover", "mouseout"], ["focusin", "focusout"]]) {
  document.addEventListener(on, (e) => { const t = e.target.closest && e.target.closest("[data-tip]"); if (t) showTip(t); });
  document.addEventListener(off, (e) => { if (e.target.closest && e.target.closest("[data-tip]")) hideTip(); });
}
window.addEventListener("scroll", hideTip, { passive: true });

// ---------------------------------------------------------------- building blocks
const panel = (title, width, tipText, ...body) => el("section", { class: `panel ${width}` },
  el("h3", {}, ...(Array.isArray(title) ? [tip(el("span", {}, title[0]), tipText), ...title.slice(1)] : [tip(el("span", {}, title), tipText)])),
  ...body);
const empty = (text = "none") => el("span", { class: "nothing" }, text);
const show = (v) => (v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length) ? null :
  Array.isArray(v) ? v.join(", ") : typeof v === "object" && !(v instanceof Node) ?
    Object.entries(v).map(([k, x]) => `${k} = ${x}`).join(", ") || null : v);

function kv(rows) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v, t] of rows) {
    const value = show(v);
    dl.append(tip(el("dt", {}, k), t), el("dd", { class: value === null ? "none" : "" }, value === null ? "none" : value));
  }
  return dl;
}

function kpi(label, value, sub, tone, tipText) {
  return tip(el("div", { class: `kpi ${tone || ""}` }, el("div", { class: "k" }, label),
    el("div", { class: "v" }, value), sub ? el("div", { class: "s" }, sub) : null), tipText);
}

function utilTone(u, sat) {
  if (u === null || u === undefined || !sat) return "";
  return u >= sat.spill_at ? "bad" : u >= sat.prewarm_at ? "warn" : "ok";
}

function table(headers, rows) {
  return el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ...headers.map(([h, t, cls]) => tip(el("th", { class: cls || "" }, h), t)))),
    el("tbody", {}, ...rows)));
}

// ---------------------------------------------------------------- blocks of one workload
function kpis(w) {
  const s = w.stored || {};
  const home = w.regions.find((r) => r.role === "home");
  const overflow = [s.overflow, ...(s.extras || [])].filter(Boolean);
  const share = s.weights && home ? 1 - (s.weights[home.region] || 0) : 0;
  const phase = w.stored ? s.phase : "NONE";
  const phaseTone = { CLOSED: "ok", HUNTING: "warn", SPILLING: "bad", DRAINING: "info" }[phase] || "";
  return el("div", { class: "kpis" },
    kpi("Phase", el("span", { class: `phase ${phase}` }, w.stored ? phase : "NO STATE"), s.reason || "", phaseTone, TIPS.phase),
    kpi("Controller", w.stored ? fmtAge(w.age_seconds) : "never",
      w.stale ? "ago: stale, routers send 100% home" : "since its last write", w.stale ? "bad" : "ok", TIPS.freshness),
    kpi("Home utilization", w.saturation ? num(s.utilization) : "-",
      w.saturation ? `spill at ${w.saturation.spill_at}, close below ${w.saturation.close_at}` : "no saturation signal",
      utilTone(s.utilization, w.saturation), TIPS.homeUtil),
    kpi("Overflow share", pct(share), overflow.length ? overflow.join(", ") : "all traffic home",
      share > 0 ? "warn" : "ok", TIPS.share),
    kpi("Overflow Regions", `${overflow.length} / ${w.settings.max_overflow_regions || 1}`,
      (s.hunting || []).length ? `hunting ${s.hunting.join(", ")}` : "no hunt", (s.hunting || []).length ? "warn" : "",
      TIPS.overflowRegions),
    kpi("Next action", w.now.actions.length ? String(w.now.actions.length) : "none",
      w.now.actions.length ? w.now.actions[0] : "if the controller ran now", w.now.actions.length ? "info" : "", TIPS.next));
}

function trafficPanel(w, colors) {
  const weights = (w.stored && w.stored.weights) || {};
  const bar = el("div", { class: "bar" });
  const entries = Object.entries(weights).filter(([, v]) => v > 0);
  if (!entries.length) bar.append(el("span", { style: { flex: "1", color: "var(--mute)" } }, "no weights"));
  for (const [r, v] of entries) {
    bar.append(el("span", { title: `${r}: ${pct(v)}`, style: { flex: String(v), background: colors[r] } },
      v >= 0.15 ? `${r} ${pct(v)}` : pct(v)));
  }
  const chips = el("div", { class: "chips" }, ...w.regions.map((r) => el("span", { class: "chip" },
    el("span", { class: "swatch", style: { background: colors[r.region] } }), `${r.region} `,
    el("b", {}, pct(weights[r.region] || 0)), el("span", { class: "sub" }, r.role))));
  return panel(["Traffic split", el("span", { class: "hint" }, "what routers use now")], "w6", TIPS.traffic, bar, chips);
}

function gaugeRow(label, value, sat, tipText) {
  const max = 1.5;
  const g = el("div", { class: "gauge" });
  if (value !== null && value !== undefined) {
    const tone = utilTone(value, sat);
    g.append(el("div", { class: `fill ${tone === "ok" ? "" : tone}`, style: { width: `${Math.min(value, max) / max * 100}%` } }));
  }
  if (sat) {
    for (const [cls, v, t] of [["close", sat.close_at, TIPS.markClose], ["prewarm", sat.prewarm_at, TIPS.markPrewarm],
      ["spill", sat.spill_at, TIPS.markSpill]]) {
      g.append(tip(el("div", { class: `mark ${cls}`, style: { left: `${v / max * 100}%` } }), `${t} (${v})`));
    }
  }
  return el("div", { class: "gauge-row" },
    el("div", { class: "gauge-label" }, tip(el("span", {}, label), tipText),
      el("b", {}, value === null || value === undefined ? "no data" : num(value))), g);
}

function loadPanel(w) {
  const s = w.stored || {};
  if (!w.saturation) return panel("Load", "w6", TIPS.load, empty("no saturation signal configured"));
  const rows = [gaugeRow("Home (demand ÷ home capacity)", s.utilization, w.saturation, TIPS.homeUtil)];
  if (s.phase === "SPILLING" && s.total_utilization !== null && s.total_utilization !== undefined) {
    rows.push(gaugeRow("Home + overflow (demand ÷ all capacity)", s.total_utilization, w.saturation, TIPS.totalUtil));
  }
  const sat = w.saturation;
  return panel(["Load", el("span", { class: "hint" }, "scale 0 to 1.5")], "w6", TIPS.load, ...rows,
    el("div", { class: "marks-legend" },
      tip(el("span", {}, el("i", { style: { background: "var(--ok)" } }), `close below ${sat.close_at}`), TIPS.markClose),
      tip(el("span", {}, el("i", { style: { background: "var(--warn)" } }), `pre-warm at ${sat.prewarm_at}`), TIPS.markPrewarm),
      tip(el("span", {}, el("i", { style: { background: "var(--bad)" } }), `spill at ${sat.spill_at}`), TIPS.markSpill)));
}

function statePanel(w) {
  const s = w.stored || {};
  const tags = (items, tone) => (items.length ? el("span", {}, ...items.map((t) => el("span", { class: `tag ${tone || ""}` }, t))) : null);
  const growing = Object.entries(s.growing || {}).map(([r, g]) => `${r} → ${g.target} since ${fmtTime(g.since)}`);
  const blocked = Object.entries(s.grow_blocked || {}).map(([r, t]) => `${r} until ${fmtTime(t)}`);
  const retiring = Object.entries(s.retiring || {}).map(([r, t]) => `${r} since ${fmtTime(t)}`);
  const f = s.last_grow_failure;
  return panel("Spill state", "w6", TIPS.state, kv([
    ["First overflow", s.overflow || null, TIPS.firstOverflow],
    ["Extra Regions", tags(s.extras || []), TIPS.extras],
    ["Hunting", tags((s.hunting || []).map((r) => `${r}${s.hunt_since ? ` since ${fmtTime(s.hunt_since)}` : ""}`), "warn"), TIPS.hunting],
    ["Growing", tags(growing, "warn"), TIPS.growing],
    ["Growth blocked", tags(blocked, "bad"), TIPS.blocked],
    ["Retiring", tags(retiring), TIPS.retiring],
    ["Home down", s.home_down ? el("span", { class: "tag bad" }, "yes") : null, TIPS.homeDown],
    ["Home unhealthy", s.home_unhealthy ? el("span", { class: "tag bad" }, "yes") : null, TIPS.homeUnhealthy],
    ["Last growth failure", f ? `${f.region} at ${fmtTime(f.t)}: ${f.reason}` : null, TIPS.lastFailure],
  ]));
}

function nextPanel(w) {
  const list = w.now.actions.length ? el("ul", { class: "actions" }, ...w.now.actions.map((a) => el("li", {}, a)))
    : empty("nothing: the controller would leave everything as it is");
  return panel(["If the controller ran now", el("span", { class: "hint" }, `${w.now.phase}: ${w.now.reason}`)], "w6", TIPS.next, list);
}

function regionsPanel(w, colors) {
  const rows = w.regions.map((r) => {
    const dot = r.status === "serving" ? "serving" : r.status === "creating" ? "creating" : r.status === "not created" ? "absent" : "bad";
    const missingNote = r.status === "not created" ? "created when needed" : r.status === "not found" ? "endpoint missing in this Region" : null;
    return el("tr", {},
      el("td", {}, el("span", { class: "swatch", style: { background: colors[r.region], marginRight: "8px" } }), r.region,
        el("div", { class: "sub" }, r.role)),
      el("td", {}, r.endpoint, r.inference_component ? el("div", { class: "sub" }, `component ${r.inference_component}`) : null,
         r.kind === "eks" ? el("div", { class: "sub" }, `EKS ${r.cluster} · ${r.namespace}`) : null),
      el("td", { class: r.status === "not found" ? "missing" : "" }, el("span", { class: `dot ${dot}` }), r.status,
        missingNote ? el("div", { class: "sub" }, missingNote) : null,
        r.flags.length ? el("div", { class: "sub" }, r.flags.join(" · ")) : null),
      el("td", { class: "num" }, r.current === null ? "-" : `${r.current} / ${r.desired}`),
      el("td", {}, r.instance_type || "-",
        r.capacity_mix && r.capacity_mix.length ? el("div", { class: "sub" }, r.capacity_mix.map(([k, n]) => `${n} ${k}`).join(" · ")) : null,
        r.spot_fraction ? el("div", { class: "sub" }, `Spot share ${pct(r.spot_fraction)}`) : null,
        r.reservation ? el("div", { class: r.reservation[0] >= r.reservation[1] ? "sub warn" : "sub" },
          `reservation ${r.reservation[0]} / ${r.reservation[1]} in use${r.reservation[0] >= r.reservation[1] ? " (full)" : ""}`) : null),
      el("td", { class: "num" }, num(r.concurrency, 1)),
      el("td", { class: "num" }, r.capacity === null ? "-" : num(r.capacity, 0)),
      el("td", { class: "num" }, pct(r.weight)));
  });
  return panel(["Regions", el("span", { class: "hint" }, "as the controller observes them now")], "w12", TIPS.regions,
    table([["Region", TIPS.colRegion], ["Endpoint", TIPS.colEndpoint], ["Status", TIPS.colStatus],
      ["Running / desired", TIPS.colCount, "num"], ["Instance type", TIPS.colType], ["Concurrency per copy", TIPS.colConc, "num"],
      ["Capacity", TIPS.colCap, "num"], ["Weight", TIPS.colWeight, "num"]], rows));
}

function networkCell(e) {
  const n = e.network;
  if (!n) return tip(el("td", {}, empty("set on your endpoint")), TIPS.colNetworkOwned);
  return tip(el("td", {},
    n.vpc ? el("div", {}, "VPC") : el("div", {}, "no VPC"),
    n.vpc ? el("div", { class: "sub" }, n.vpc.subnets.join(", ")) : null,
    n.vpc ? el("div", { class: "sub" }, n.vpc.security_group_ids.join(", ")) : null,
    el("div", { class: "sub" }, n.isolation ? "network isolation on" : "network isolation off")), TIPS.colNetwork);
}

function endpointsConfigPanel(w, colors) {
  const c = w.config;
  const rows = c.endpoints.map((e) => el("tr", {},
    el("td", { class: "num" }, e.fallback_rank === null ? "home" : String(e.fallback_rank)),
    el("td", {}, el("span", { class: "swatch", style: { background: colors[e.region], marginRight: "8px" } }), e.region,
      el("div", { class: "sub" }, e.role)),
    el("td", {}, e.name, e.inference_component ? el("div", { class: "sub" }, `component ${e.inference_component}`) :
      e.variant ? el("div", { class: "sub" }, `variant ${e.variant}`) : null),
    el("td", { class: "num" }, String(e.min)),
    el("td", {}, e.instance_types.length ? el("ol", { class: "types" }, ...e.instance_types.map((t) => el("li", {}, t))) :
      empty(e.kind === "eks" ? "see the Regions tab" : e.role === "on-demand" ? "not created yet" : "endpoint not found"),
      e.instance_pool ? el("div", { class: "sub" }, "Instance Pool, tried in this order") : null,
      e.types_from !== "deployed endpoint config" && e.deployed_types.length &&
        e.deployed_types.join(",") !== e.instance_types.join(",") ?
        el("div", { class: "sub" }, `running endpoint was created with: ${e.deployed_types.join(" → ")}`) : null),
    tip(el("td", {}, e.types_from || "-"), e.types_from === "deployed endpoint config" ?
      "Not in the config file: this endpoint already exists, so its instance types are read from its endpoint config in SageMaker." :
      e.types_from === "cluster nodes" ? "EKS and HyperPod: the instance type is the label of the node the model's pods run on, read live on the Regions tab." : null),
    networkCell(e)));
  return panel(["Endpoints and fallback order", el("span", { class: "hint" }, `order: ${c.fallback_order.join(" → ") || "none"}`)],
    "w12", TIPS.fallbackOrder,
    table([["Order", TIPS.fallbackOrder, "num"], ["Region", TIPS.colRegion], ["Endpoint", TIPS.colEndpoint],
      ["min", "Warm endpoints (min >= 1) are never scaled by the controller; cold ones (min = 0) are pre-warmed to 1 when hunted. On-demand endpoints are created and deleted."],
      ["Instance types (priority)", TIPS.colTypes], ["From", "Where the instance type list comes from: the blueprint or this Region's override (on-demand endpoints the controller creates), the deployed endpoint config (SageMaker endpoints that already exist: home, warm and cold fallbacks), or the cluster's nodes (EKS and HyperPod, read live)."],
      ["Network", TIPS.colNetwork]], rows));
}

function blueprintPanel(w) {
  const b = w.config.blueprint;
  if (!b) return panel("Blueprint", "w6", TIPS.blueprint, empty("no on-demand fallbacks"));
  return panel("Blueprint for on-demand endpoints", "w6", TIPS.blueprint, kv([
    ["Image", b.image, BP_TIPS.image], ["Model data", b.model_data, BP_TIPS.model_data],
    ["Execution role", b.execution_role_arn, BP_TIPS.execution_role_arn],
    ["Instance types", b.instance_types.join(" → "), BP_TIPS.instance_types],
    ["Inference AMI", b.inference_ami_version, BP_TIPS.inference_ami_version],
    ["Provisioning timeout", `${b.provision_timeout_seconds} s`, BP_TIPS.provision_timeout_seconds],
    ["Startup timeout", `${b.startup_timeout_seconds} s`, BP_TIPS.startup_timeout_seconds],
    ["Max instances", String(b.max_instances), BP_TIPS.max_instances],
    ["Scaling metric", b.scaling_metric ? `${b.scaling_metric} (target ${b.scaling_target})` : "none: the controller grows it",
      BP_TIPS.scaling_metric],
    ["Environment", b.environment_keys, BP_TIPS.environment_keys],
    ["VPC", Object.keys(b.vpc || {}).length
      ? `${Object.keys(b.vpc).join(", ")}: subnets and security groups in the Network column above`
      : "none: containers have SageMaker's default network", BP_TIPS.vpc],
    ["Network isolation", b.network_isolation ? "on" : "off", BP_TIPS.network_isolation],
  ]));
}

let CALLER_NETWORKS = [];  // from the last snapshot; the same for every workload

function callerNetworksPanel() {
  const nets = CALLER_NETWORKS;
  if (!nets.length) {
    return panel("Callers' network", "w12", TIPS.callerNetworks,
      empty("none configured: callers reach every Region's API over the internet or a NAT gateway"));
  }
  const rows = [];
  for (const n of nets) {
    const how = n.mode === "private"
      ? n.regions.map((r) => `${r.region}: endpoint VPC ${r.endpoint_vpc_cidr} on ${r.transit_gateway}`)
      : [`allow list: SageMaker Runtime in ${n.regions.map((r) => r.region).join(", ")}, DynamoDB in ${n.region}` +
         (n.extra_domains.length ? `, ${n.extra_domains.join(", ")}` : "")];
    rows.push(el("tr", {},
      el("td", {}, n.id), el("td", {}, n.region), el("td", {}, n.cidrs.join(", ")),
      tip(el("td", {}, n.mode), n.mode === "private" ? TIPS.netPrivate : TIPS.netNat),
      el("td", {}, ...how.map((h) => el("div", {}, h))),
      el("td", {}, ...n.stacks.map((x) => el("div", { class: "sub" }, x)))));
  }
  return panel("Callers' network", "w12", TIPS.callerNetworks,
    table([["Name", "The [[caller_networks]] id; it names the stacks."], ["Callers' Region", null],
      ["Callers' CIDRs", "Admitted to the endpoints (private) or used by the firewall rule group (nat)."],
      ["Mode", null], ["How other Regions are reached", null], ["Stacks", "Deployed with cdk deploy -c caller_network=true."]], rows));
}

function signalsPanel(w) {
  const sat = w.config.saturation, t = w.config.trigger;
  const rows = [];
  if (sat) {
    for (const k of ["per_copy_capacity", "by_type", "prewarm_at", "spill_at", "close_at", "window_seconds", "max_share", "max_step"]) {
      rows.push([k, k === "window_seconds" ? `${sat[k]} s` : sat[k], SAT_TIPS[k]]);
    }
  } else {
    rows.push(["saturation", null, TIPS.saturation]);
  }
  rows.push(["trigger", t ? `${t.namespace} ${t.metric} ${t.stat} ${t.comparison} ${t.threshold} (${t.period} s, ${t.region})` : null, TIPS.trigger]);
  if (t && Object.keys(t.dimensions).length) rows.push(["trigger dimensions", t.dimensions, TIPS.trigger]);
  rows.push(["model version tag", w.model_version, "Fallbacks receive traffic only if their endpoint or component has the tag xr:model-version with this value."]);
  rows.push(["allowed Regions", w.allowed_regions, "Residency: the controller never uses a Region outside this list for this workload."]);
  return panel("Spill signals", "w6", TIPS.saturation, kv(rows));
}

function settingsPanel(w) {
  const rows = w.config.settings.map((x) => el("tr", {},
    tip(el("td", { class: "mono" }, x.key), SETTING_TIPS[x.key]),
    el("td", { class: "num" }, show(x.value) ?? "-"),
    el("td", { class: "num sub" }, x.is_default ? "default" : `default ${show(x.default)}`),
    el("td", { class: "sub" }, SETTING_TIPS[x.key] || "")));
  return panel("Timing and limits", "w12", TIPS.settings,
    table([["Setting", TIPS.settings], ["Value", "The value in effect for this workload.", "num"],
      ["", "Whether it differs from the built-in default.", "num"], ["Meaning", ""]], rows));
}

// ---------------------------------------------------------------- trends (time series charts)
const RANGES = [[3, "3 h"], [24, "24 h"], [168, "7 days"]];
let RANGE = Number(localStorage.getItem("xr_range")) || 3;
if (!RANGES.some(([h]) => h === RANGE)) RANGE = 3;
const METRICS = {};  // hours -> {at, data, error, loading}

async function loadMetrics(force = false) {
  const m = METRICS[RANGE] || (METRICS[RANGE] = {});
  if (m.loading || (!force && m.at && Date.now() - m.at < 60000)) return;
  m.loading = true;
  try {
    const headers = {};
    if (AUTH) { const t = token(); if (!t) return; headers.Authorization = `Bearer ${t}`; }
    const r = await fetch(`/api/metrics?hours=${RANGE}`, { cache: "no-store", headers });
    const data = await r.json();
    if (!r.ok) throw new Error(data.fatal || `HTTP ${r.status}`);
    Object.assign(m, { data, at: Date.now(), error: "" });
  } catch (e) {
    m.error = `Could not load metrics: ${e.message || e}`;
  } finally {
    m.loading = false;
    if (LAST) render(LAST);
  }
}

function svgEl(tag, attrs) {
  const n = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    // CSS variables (theme colors) work in style, not in SVG presentation attributes.
    if ((k === "stroke" || k === "fill") && String(v).startsWith("var(")) n.style[k] = v;
    else n.setAttribute(k, String(v));
  }
  return n;
}

// series: [{name, color, points: [[t, v]], dash, area}]; stacked adds areas on top of each other.
// A round axis maximum (1, 2, 2.5, 5 x 10^k); integer charts get an even whole number so ticks stay whole.
function niceMax(v, integer) {
  if (!(v > 0)) return integer ? 2 : 1;
  const e = Math.pow(10, Math.floor(Math.log10(v)));
  const m = [1, 2, 2.5, 5, 10].find((c) => c * e >= v) * e;
  return integer ? Math.max(2, Math.ceil(m / 2) * 2) : m;
}

// Split a series where datapoints are missing (controller stopped, no traffic): no line across a gap.
function segments(points, gap) {
  const out = [];
  let cur = [];
  for (const p of points) {
    if (cur.length && p[0] - cur[cur.length - 1][0] > gap) { out.push(cur); cur = []; }
    cur.push(p);
  }
  if (cur.length) out.push(cur);
  return out;
}

function chart({ title, tipText, series, stacked = false, yFmt = (v) => num(v), marks = [], unit = "", hours, height = 150,
  integer = false, period = 60 }) {
  const W = 640, H = height, L = 46, R = 8, T = 10, B = 22;
  const now = Date.now() / 1000, t0 = now - hours * 3600;
  const live = series.filter((x) => x.points && x.points.length);
  let stacks = null, ymax = 0;
  if (stacked && live.length) {
    const times = [...new Set(live.flatMap((x) => x.points.map((p) => p[0])))].sort((a, b) => a - b);
    const at = live.map((x) => new Map(x.points.map((p) => [p[0], p[1]])));
    let base = times.map(() => 0);
    stacks = live.map((x, i) => {
      const top = times.map((t, k) => base[k] + (at[i].get(t) || 0));
      const layer = { lo: base, hi: top, times };
      base = top;
      return layer;
    });
    ymax = Math.max(...base, 0);
  } else {
    ymax = Math.max(0, ...live.flatMap((x) => x.points.map((p) => p[1])), ...marks.map((m) => m.value));
  }
  ymax = niceMax(ymax, integer) * 1.08;
  const X = (t) => L + (Math.min(Math.max(t, t0), now) - t0) / (now - t0) * (W - L - R);
  const Y = (v) => T + (1 - v / ymax) * (H - T - B);
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "tchart", preserveAspectRatio: "none" });
  for (const f of [0, 0.5, 1]) {
    svg.append(svgEl("line", { x1: L, x2: W - R, y1: Y(ymax / 1.08 * f), y2: Y(ymax / 1.08 * f), class: "grid" }));
    const lbl = svgEl("text", { x: L - 6, y: Y(ymax / 1.08 * f) + 4, class: "axis", "text-anchor": "end" });
    lbl.textContent = yFmt(ymax / 1.08 * f);
    svg.append(lbl);
  }
  for (const [f, anchor] of [[0, "start"], [0.5, "middle"], [1, "end"]]) {
    const t = t0 + f * (now - t0);
    const lbl = svgEl("text", { x: X(t), y: H - 6, class: "axis", "text-anchor": anchor });
    lbl.textContent = hours > 24 ? fmtDateTime(t).slice(5, 16) : fmtTime(t).slice(0, 5);
    svg.append(lbl);
  }
  for (const m of marks) {
    svg.append(svgEl("line", { x1: L, x2: W - R, y1: Y(m.value), y2: Y(m.value), stroke: m.color, class: "mark-line" }));
  }
  if (stacks) {
    stacks.forEach((layer, i) => {
      const idx = layer.times.map((t, k) => [t, k]);
      for (const seg of segments(idx, period * 2.5)) {
        const ks = seg.map((p) => p[1]);
        if (ks.length === 1) {
          svg.append(svgEl("circle", { cx: X(layer.times[ks[0]]), cy: Y(layer.hi[ks[0]]), r: 2.5, fill: live[i].color }));
          continue;
        }
        const up = ks.map((k) => `${X(layer.times[k]).toFixed(1)},${Y(layer.hi[k]).toFixed(1)}`);
        const down = ks.map((k) => `${X(layer.times[k]).toFixed(1)},${Y(layer.lo[k]).toFixed(1)}`).reverse();
        svg.append(svgEl("polygon", { points: [...up, ...down].join(" "), fill: live[i].color, "fill-opacity": 0.75, stroke: live[i].color }));
      }
    });
  } else {
    for (const x of live) {
      for (const seg of segments(x.points, period * 2.5)) {
        if (seg.length === 1) {  // a lone datapoint: a dot, not an invisible zero-length line
          svg.append(svgEl("circle", { cx: X(seg[0][0]), cy: Y(seg[0][1]), r: 2.5, fill: x.color }));
          continue;
        }
        svg.append(svgEl("polyline", { points: seg.map(([t, v]) => `${X(t).toFixed(1)},${Y(v).toFixed(1)}`).join(" "),
          fill: "none", stroke: x.color, "stroke-width": 1.8, "stroke-dasharray": x.dash ? "5 4" : "none" }));
      }
    }
  }
  const cursor = svgEl("line", { x1: 0, x2: 0, y1: T, y2: H - B, class: "cursor", visibility: "hidden" });
  svg.append(cursor);
  // Hover: every series' value at the nearest datapoint.
  svg.addEventListener("mousemove", (e) => {
    const box = svg.getBoundingClientRect();
    const t = t0 + ((e.clientX - box.left) / box.width * W - L) / (W - L - R) * (now - t0);
    const lines = [fmtDateTime(t) + ` ${tzLabel()}`];
    for (const x of live) {
      let best = null;
      for (const p of x.points) if (!best || Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
      if (best && Math.abs(best[0] - t) <= hours * 3600 / 60) lines.push(`${x.name}: ${yFmt(best[1])}${unit}`);
    }
    cursor.setAttribute("x1", X(t)); cursor.setAttribute("x2", X(t)); cursor.setAttribute("visibility", "visible");
    tipBox.textContent = lines.join("\n");
    tipBox.hidden = false;
    const b = tipBox.getBoundingClientRect();
    tipBox.style.left = `${Math.min(e.clientX + 14, window.innerWidth - b.width - 8)}px`;
    tipBox.style.top = `${Math.max(8, e.clientY - b.height - 10)}px`;
  });
  svg.addEventListener("mouseleave", () => { cursor.setAttribute("visibility", "hidden"); hideTip(); });
  const legend = el("div", { class: "legend" }, ...series.map((x) => {
    const lastP = x.points && x.points.length ? x.points[x.points.length - 1] : null;
    // The legend shows the current value: an old last datapoint is labelled with its time.
    const value = lastP === null ? "no data" : `${yFmt(lastP[1])}${unit}` +
      (now - lastP[0] > period * 3 ? ` at ${hours > 24 ? fmtDateTime(lastP[0]).slice(5, 16) : fmtTime(lastP[0]).slice(0, 5)}` : "");
    return el("span", { class: "chip" }, el("span", { class: x.dash ? "swatch dashed" : "swatch", style: { background: x.color } }),
      `${x.name} `, el("b", {}, value));
  }));
  return el("div", { class: "tbox" }, el("div", { class: "gauge-label" }, tip(el("span", {}, title), tipText)),
    live.length ? svg : el("div", { class: "nodata" }, "no data in this period"), legend);
}

function trendsPanel(w, colors) {
  const m = METRICS[RANGE] || {};
  const d = m.data && m.data.workloads ? m.data.workloads[w.id] : null;
  const buttons = el("span", { class: "range" }, ...RANGES.map(([h, label]) => {
    const b = el("button", { type: "button", class: h === RANGE ? "range-btn active" : "range-btn" }, label);
    b.addEventListener("click", () => { RANGE = h; localStorage.setItem("xr_range", String(h)); render(LAST); loadMetrics(); });
    return b;
  }));
  const head = ["Trends", buttons];
  if (!d) {
    return panel(head, "w12", TIPS.trends, el("div", { class: "nodata" }, m.error || (m.loading ? "loading ..." : "no data yet")));
  }
  const S = d.series, regions = w.regions.map((r) => r.region), hours = RANGE, period = m.data.period || 60;
  const sat = w.saturation;
  const routerOn = regions.some((r) => (d.regions[r] || {}).latency_p90 && d.regions[r].latency_p90.length);
  const latency = routerOn
    ? chart({ period, title: "Latency seen by callers, p90", tipText: TIPS.latency, hours, unit: " s", yFmt: (v) => num(v, 1),
        series: regions.map((r) => ({ name: r, color: colors[r], points: (d.regions[r] || {}).latency_p90 })) })
    : chart({ period, title: "Model latency, p90 (SageMaker; router metrics are off)", tipText: TIPS.modelLatency, hours, unit: " s",
        yFmt: (v) => num(v, 1), series: regions.map((r) => ({ name: r, color: colors[r], points: (d.regions[r] || {}).model_latency_p90 })) });
  const eksRegions = regions.filter((r) => ((d.regions[r] || {}).queue_running || []).length);
  const queue = eksRegions.length ? chart({ period, title: "Model queue (vLLM running + waiting)", tipText: TIPS.queue, hours,
      integer: true, yFmt: (v) => num(v, 0), series: eksRegions.flatMap((r) => [
        { name: `${r} running`, color: colors[r], points: (d.regions[r] || {}).queue_running },
        { name: `${r} waiting`, color: colors[r], dash: true, points: (d.regions[r] || {}).queue_waiting }]) }) : null;
  const ttfbOn = routerOn && regions.some((r) => ((d.regions[r] || {}).ttfb_p90 || []).length);
  const grid = el("div", { class: "tgrid" },
    chart({ period, title: "Demand and capacity (concurrent requests)", tipText: TIPS.demandCapacity, hours, integer: true, yFmt: (v) => num(v, 0),
      series: [{ name: "demand", color: "var(--accent)", points: S.demand },
        { name: "home capacity", color: "var(--ok)", points: S.capacity_home, dash: true },
        { name: "home + overflow capacity", color: "var(--info)", points: S.capacity_total, dash: true }] }),
    chart({ period, title: "Running copies or instances per Region", tipText: TIPS.running, hours, stacked: true, integer: true, yFmt: (v) => num(v, 0),
      series: regions.map((r) => ({ name: r, color: colors[r], points: (d.regions[r] || {}).running_units })) }),
    latency,
    queue,
    ttfbOn ? chart({ period, title: "Time to first byte seen by callers, p90", tipText: TIPS.ttfb, hours, unit: " s", yFmt: (v) => num(v, 2),
      series: regions.map((r) => ({ name: r, color: colors[r], points: (d.regions[r] || {}).ttfb_p90 })) })
      : chart({ period, title: "Home utilization", tipText: TIPS.homeUtil, hours, yFmt: (v) => num(v),
        series: [{ name: "utilization", color: "var(--accent)", points: S.home_utilization }],
        marks: sat ? [{ value: sat.close_at, color: "var(--ok)" }, { value: sat.prewarm_at, color: "var(--warn)" },
          { value: sat.spill_at, color: "var(--bad)" }] : [] }),
    chart({ period, title: "Overflow share", tipText: TIPS.share, hours, yFmt: pct,
      series: [{ name: "share", color: "var(--warn)", points: S.overflow_share }] }),
    chart({ period, title: "Overflow Regions", tipText: TIPS.overflowRegions, hours, integer: true, yFmt: (v) => num(v, 0),
      series: [{ name: "Regions", color: "var(--info)", points: S.overflow_regions }] }));
  const note = el("div", { class: "sub" }, `${hours === 3 ? "1-minute" : hours === 24 ? "5-minute" : "30-minute"} maximum` +
    (m.error ? ` · ${m.error}` : "") + (!routerOn ? " · caller latency needs router metrics (Router(..., metrics_namespace=\"XrOverflow/Router\"))" : ""));
  return panel(head, "w12", TIPS.trends, grid, note);
}

// ---------------------------------------------------------------- tabs
const TABS = [["overview", "Overview"], ["regions", "Regions"], ["decisions", "Decisions"], ["config", "Configuration"]];
const activeTab = {};

function tabContent(w, tab, colors, metrics, snap) {
  if (tab === "regions") return [regionsPanel(w, colors)];
  if (tab === "decisions") return [decisionsPanel(w, snap)];
  if (tab === "config") return [endpointsConfigPanel(w, colors), blueprintPanel(w), signalsPanel(w), callerNetworksPanel(),
    settingsPanel(w)];
  return [trafficPanel(w, colors), loadPanel(w), statePanel(w), nextPanel(w), trendsPanel(w, colors)];
}

function workloadSection(w, metrics, snap) {
  const colors = regionColors(w);
  const tab = activeTab[w.id] || "overview";
  const section = el("section", { class: "workload" },
    el("div", { class: "workload-head" }, el("h2", {}, w.id),
      el("span", { class: "meta" }, `home ${w.home}`),
      el("span", { class: "meta" }, `${w.regions.length - 1} fallback Region${w.regions.length === 2 ? "" : "s"}`)));
  const home = w.regions.find((r) => r.role === "home");
  if (home && home.status !== "serving") {
    section.append(el("div", { class: "alert" }, home.status === "not found" ?
      `Home endpoint ${home.endpoint} not found in ${home.region}.` : home.status === "cannot be observed" ?
      `Home endpoint ${home.endpoint} in ${home.region} cannot be observed (see the Regions tab and the dashboard's log).` :
      `Home endpoint ${home.endpoint} in ${home.region} is ${home.status}.`));
  }
  if (!w.stored) {
    section.append(el("div", { class: "alert" }, "No stored state: the controller has not run, or this is the wrong table."));
  }
  const bar = el("div", { class: "tabs", role: "tablist" }, ...TABS.map(([id, label]) => {
    const b = el("button", { type: "button", role: "tab", class: id === tab ? "tab active" : "tab",
      "aria-selected": id === tab ? "true" : "false" }, label);
    b.addEventListener("click", () => { activeTab[w.id] = id; if (LAST) render(LAST); });
    return b;
  }));
  section.append(kpis(w), bar, el("div", { class: "panels", role: "tabpanel" }, ...tabContent(w, tab, colors, metrics, snap)));
  return section;
}

// ---------------------------------------------------------------- decisions (with "load earlier")
// One history for all workloads (the log group is shared); each workload's tab shows its own rows.
const DECISIONS = { older: [], nextBefore: null, more: true, loading: false, error: "" };
const decisionKey = (d) => `${d.t}|${d.workload}|${d.region}|${d.text}`;

function allDecisions(snap) {
  const seen = new Set(), all = [];
  for (const d of [...(snap.decisions || []), ...DECISIONS.older]) {
    const k = decisionKey(d);
    if (!seen.has(k)) { seen.add(k); all.push(d); }
  }
  all.sort((a, b) => b.t - a.t);
  if (DECISIONS.nextBefore === null) {
    const ts = (snap.decisions || []).map((d) => d.t);
    DECISIONS.nextBefore = ts.length ? Math.min(...ts) : (snap.generated_at || Date.now() / 1000) - 7200;
  }
  return all;
}

function decisionsPanel(w, snap) {
  const mine = allDecisions(snap).filter((d) => d.workload === w.id);
  const rows = mine.map((d) => el("tr", {},
    el("td", { class: "nowrap" }, fmtDateTime(d.t)), el("td", { class: "nowrap" }, d.region),
    el("td", { class: d.failed ? "mono failed wrap" : "mono wrap" }, d.text)));
  const btn = el("button", { type: "button", class: "ghost", disabled: DECISIONS.loading || !DECISIONS.more },
    DECISIONS.loading ? "Loading ..." : DECISIONS.more ? "Load earlier" : "No earlier decisions (30-day log retention)");
  btn.addEventListener("click", loadEarlier);
  const note = DECISIONS.error || `${mine.length} shown · searched back to ${fmtDateTime(DECISIONS.nextBefore)} ${tzLabel()}`;
  const tableEl = el("table", { class: "fixed" },
    el("colgroup", {}, el("col", { class: "c-time" }), el("col", { class: "c-region" }), el("col", {})),
    el("thead", {}, el("tr", {},
      tip(el("th", {}, `Time (${tzLabel()})`), "When the controller logged the action, in the time zone chosen at the top of the page."),
      tip(el("th", {}, "Region"), "Region the action applies to."),
      tip(el("th", {}, "Action"), "The action as the controller logged it. Red: the call failed (the reason is in the controller log); the controller retries or blocks it on the next poll."))),
    el("tbody", {}, ...(rows.length ? rows : [el("tr", {}, el("td", { colspan: 3, class: "nothing" }, "no actions in this period"))])));
  return panel(["Controller decisions", el("span", { class: "hint" }, "last 2 hours, then earlier on request")], "w12", TIPS.decisions,
    el("div", { class: "table-wrap scroll10", "data-scroll": `decisions-${w.id}` }, tableEl),
    el("div", { class: "more-row" }, btn, el("span", { class: "sub" }, note)));
}

async function loadEarlier() {
  if (DECISIONS.loading || !DECISIONS.more) return;
  DECISIONS.loading = true;
  DECISIONS.error = "";
  if (LAST) render(LAST);
  try {
    const headers = {};
    if (AUTH) {
      const t = token();
      if (!t) { await signIn(); return; }
      headers.Authorization = `Bearer ${t}`;
    }
    const r = await fetch(`/api/decisions?before=${encodeURIComponent(DECISIONS.nextBefore)}`, { cache: "no-store", headers });
    const page = await r.json();
    if (!r.ok) throw new Error(page.fatal || `HTTP ${r.status}`);
    DECISIONS.older.push(...page.decisions);
    DECISIONS.nextBefore = page.next_before;
    DECISIONS.more = page.more;
  } catch (e) {
    DECISIONS.error = `Could not load earlier decisions: ${e.message || e}`;
  } finally {
    DECISIONS.loading = false;
    if (LAST) render(LAST);
  }
}

let LAST = null;
function render(snap) {
  CALLER_NETWORKS = snap.caller_networks || [];
  LAST = snap;
  const errors = document.getElementById("errors");
  const list = [...(snap.errors || [])];
  if (snap.fatal) list.push(snap.fatal);
  errors.hidden = !list.length;
  errors.textContent = list.join("\n");
  const lim = snap.limits || {};
  const limBox = document.getElementById("limits");
  limBox.hidden = !lim.max_total_instances;
  if (lim.max_total_instances) {
    const full = lim.managed_units >= lim.max_total_instances;
    limBox.className = full ? "limits full" : "limits";
    limBox.replaceChildren(tip(el("span", {}, "Instances the controller runs, all workloads: "),
      "On-demand endpoint instances and pre-warmed cold fallback copies across every workload, against [limits] max_total_instances. At the cap the controller creates, pre-warms and grows nothing more (metric instance_cap_reached). Home and warm endpoints are not counted. SageMaker quotas still apply below this."),
      el("b", {}, `${lim.managed_units} of ${lim.max_total_instances}`), full ? " · cap reached: no new capacity" : "");
  }
  const box = document.getElementById("workloads");
  const scrolls = {};
  document.querySelectorAll("[data-scroll]").forEach((n) => { scrolls[n.dataset.scroll] = n.scrollTop; });
  const pageY = window.scrollY;
  box.replaceChildren(...(snap.workloads || []).map((w) => workloadSection(w, (snap.metrics || {})[w.id], snap)));
  document.querySelectorAll("[data-scroll]").forEach((n) => { if (scrolls[n.dataset.scroll]) n.scrollTop = scrolls[n.dataset.scroll]; });
  window.scrollTo(0, pageY);
  document.getElementById("updated").textContent =
    snap.generated_at ? `Last refresh ${fmtTime(snap.generated_at)}` : "no data";
}

// ---------------------------------------------------------------- theme
// auto follows the system setting; the choice is kept in localStorage (it holds nothing else).
const THEMES = ["auto", "light", "dark"];
function applyTheme(t) {
  if (t === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = t;
  document.getElementById("theme").textContent = `Theme: ${t}`;
}
function initTheme() {
  let t = localStorage.getItem("xr_theme");
  if (!THEMES.includes(t)) t = "auto";
  applyTheme(t);
  document.getElementById("theme").addEventListener("click", () => {
    t = THEMES[(THEMES.indexOf(t) + 1) % THEMES.length];
    localStorage.setItem("xr_theme", t);
    applyTheme(t);
  });
}
initTheme();
initTimeZone();

// ---------------------------------------------------------------- sign-in (hosted mode only)
// Local mode (python -m xr_overflow.ui): /ui-config.json says {"auth": null} and nothing below runs.
// Hosted mode: Amazon Cognito authorization code flow with PKCE. The access token stays in this
// tab's sessionStorage and goes only to this site's /api/ (API Gateway verifies it).
let AUTH = null;
const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes)))
  .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const randomString = () => b64url(crypto.getRandomValues(new Uint8Array(32)));
function claims(jwt) {
  try {
    return JSON.parse(atob(jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
  } catch (e) { return {}; }
}

async function signIn() {
  const verifier = randomString(), state = randomString();
  sessionStorage.setItem("xr_pkce", JSON.stringify({ verifier, state }));
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  const q = new URLSearchParams({ response_type: "code", client_id: AUTH.clientId, redirect_uri: AUTH.redirectUri,
    scope: AUTH.scopes, state, code_challenge: challenge, code_challenge_method: "S256" });
  location.assign(`${AUTH.domain}/oauth2/authorize?${q}`);
}

function signOut() {
  sessionStorage.clear();
  const q = new URLSearchParams({ client_id: AUTH.clientId, logout_uri: AUTH.redirectUri });
  location.assign(`${AUTH.domain}/logout?${q}`);
}

async function finishSignIn(params) {
  const saved = JSON.parse(sessionStorage.getItem("xr_pkce") || "{}");
  sessionStorage.removeItem("xr_pkce");
  history.replaceState({}, "", "/");
  if (!saved.state || params.get("state") !== saved.state) throw new Error("sign-in state mismatch: try again");
  const r = await fetch(`${AUTH.domain}/oauth2/token`, { method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "authorization_code", client_id: AUTH.clientId,
      code: params.get("code"), redirect_uri: AUTH.redirectUri, code_verifier: saved.verifier }) });
  if (!r.ok) throw new Error(`sign-in failed (${r.status})`);
  const t = await r.json();
  sessionStorage.setItem("xr_token", t.access_token);
  sessionStorage.setItem("xr_user", claims(t.id_token).email || claims(t.access_token).username || "");
}

function token() {
  const t = sessionStorage.getItem("xr_token");
  if (!t) return null;
  if ((claims(t).exp || 0) * 1000 < Date.now() + 30000) { sessionStorage.removeItem("xr_token"); return null; }
  return t;
}

async function initAuth() {
  const r = await fetch("/ui-config.json", { cache: "no-store" });
  if (!r.ok) return true;
  AUTH = (await r.json()).auth;
  if (!AUTH) return true;  // local mode
  const params = new URLSearchParams(location.search);
  if (params.get("error")) throw new Error(`sign-in failed: ${params.get("error_description") || params.get("error")}`);
  if (params.get("code")) await finishSignIn(params);
  if (!token()) { await signIn(); return false; }
  const user = document.getElementById("user");
  user.hidden = false;
  user.textContent = sessionStorage.getItem("xr_user") || "signed in";
  const out = document.getElementById("signout");
  out.hidden = false;
  out.addEventListener("click", signOut);
  return true;
}

async function load() {
  try {
    const headers = {};
    if (AUTH) {
      const t = token();
      if (!t) { await signIn(); return; }
      headers.Authorization = `Bearer ${t}`;
    }
    const r = await fetch("/api/snapshot", { cache: "no-store", headers });
    if (r.status === 401) { sessionStorage.removeItem("xr_token"); await signIn(); return; }
    render(await r.json());
    loadMetrics();  // at most once a minute per range
  } catch (e) {
    const errors = document.getElementById("errors");
    errors.hidden = false;
    errors.textContent = `Cannot reach the dashboard server: ${e}`;
  }
}

function fail(e) {
  const errors = document.getElementById("errors");
  errors.hidden = false;
  errors.textContent = String(e && e.message ? e.message : e);
}

initAuth().then((ready) => {
  if (!ready) return;
  document.getElementById("refresh").addEventListener("click", load);
  setInterval(() => { if (document.getElementById("auto").checked) load(); }, REFRESH_MS);
  load();
}).catch(fail);
