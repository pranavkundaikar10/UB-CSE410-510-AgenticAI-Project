"use strict";

/* ------------------------------------------------------------------ helpers */
const $ = (sel, root = document) => root.querySelector(sel);
const SVG_NS = "http://www.w3.org/2000/svg";

function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function s(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.setAttribute("class", value);
    else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value);
  }
  return node;
}

async function getJSON(url) {
  const res = await fetch(url, { cache: "no-store" });
  const body = await res.json();
  if (!res.ok) throw new Error(body.error || res.statusText);
  return body;
}

const pct = (x, digits = 0) => `${(x * 100).toFixed(digits)}%`;
const secs = (ms) => (ms === null || ms === undefined ? "" : `${(ms / 1000).toFixed(2)}s`);

const LEVEL_TONE = { FULL: "ok", PARTIAL: "warn", MINIMUM: "bad", REFUSED: "bad" };

function mark(state) {
  const svg = s("svg", { class: `mark ${state}`, viewBox: "0 0 16 16", "aria-label": state === "ok" ? "pass" : state === "fail" ? "fail" : "not recorded" });
  const d = state === "ok" ? "M3 8.5l3 3 7-7" : state === "fail" ? "M4 4l8 8M12 4l-8 8" : "M4 8h8";
  svg.append(s("path", { d }));
  return svg;
}

/* ------------------------------------------------------------------ state */
const S = {
  config: null,
  mode: "live",
  running: false,
  runStarted: 0,
  runTimer: null,
  session: 0,
  view: null,
  steps: [],
  check: null,
  replay: { id: null, frames: [], gaps: [], idx: 0, timer: null, playing: false },
  results: { files: [], name: null, data: null, open: new Set() },
  evidenceLoaded: false,
};

/* ------------------------------------------------------------------ run graph */
const NODES = {
  input: { x: 90, y: 240, w: 150, h: 58, label: "Input check" },
  scope: { x: 262, y: 240, w: 150, h: 58, label: "Scope check" },
  model: { x: 440, y: 240, w: 140, h: 62, label: "Model", sub: true },
  guard: { x: 615, y: 130, w: 130, h: 58, label: "Guard" },
  tool_logs: { x: 810, y: 52, w: 150, h: 52, label: "logs", sub: true },
  tool_metrics: { x: 810, y: 132, w: 150, h: 52, label: "metrics", sub: true },
  tool_runbooks: { x: 810, y: 212, w: 150, h: 52, label: "runbooks", sub: true },
  validate: { x: 615, y: 345, w: 140, h: 58, label: "Validate" },
  repair: { x: 440, y: 405, w: 130, h: 54, label: "Repair" },
  finish: { x: 915, y: 345, w: 130, h: 58, label: "Finish" },
  FULL: { x: 1105, y: 130, w: 150, h: 46, label: "FULL", term: true },
  PARTIAL: { x: 1105, y: 220, w: 150, h: 46, label: "PARTIAL", term: true },
  MINIMUM: { x: 1105, y: 310, w: 150, h: 46, label: "MINIMUM", term: true },
  REFUSED: { x: 1105, y: 400, w: 150, h: 46, label: "REFUSED", term: true },
  // Human review: only FULL and PARTIAL drafts pause here; a person decides later.
  review: { x: 1325, y: 290, w: 170, h: 62, label: "Awaiting review", sub: true },
  approved: { x: 1325, y: 150, w: 150, h: 58, label: "Approved" },
  EXPORTED: { x: 1545, y: 110, w: 170, h: 46, label: "EXPORTED", term: true },
  EXPORT_BLOCKED: { x: 1545, y: 195, w: 170, h: 46, label: "EXPORT BLOCKED", term: true },
  REJECTED: { x: 1545, y: 290, w: 170, h: 46, label: "REJECTED", term: true },
  EXPIRED: { x: 1545, y: 385, w: 170, h: 46, label: "EXPIRED", term: true },
};

const EDGES = [
  ["input", "scope"], ["scope", "model"], ["scope", "REFUSED", { route: "under" }],
  ["model", "guard"], ["guard", "tool_logs"], ["guard", "tool_metrics"], ["guard", "tool_runbooks"],
  ["tool_logs", "model", { route: "bus" }], ["tool_metrics", "model", { route: "bus" }], ["tool_runbooks", "model", { route: "bus" }],
  ["model", "validate"], ["validate", "repair"], ["repair", "model"], ["validate", "finish"],
  ["finish", "FULL"], ["finish", "PARTIAL"], ["finish", "MINIMUM"], ["finish", "REFUSED"],
  ["FULL", "review"], ["PARTIAL", "review"], ["review", "approved"], ["review", "REJECTED"], ["review", "EXPIRED"],
  ["approved", "EXPORTED"], ["approved", "EXPORT_BLOCKED"],
];

const graph = { edges: new Map(), nodes: new Map() };

function boundary(node, tx, ty, pad = 0) {
  const dx = tx - node.x, dy = ty - node.y;
  if (dx === 0 && dy === 0) return [node.x, node.y];
  const t = Math.min((node.w / 2 + pad) / Math.abs(dx || 1e-9), (node.h / 2 + pad) / Math.abs(dy || 1e-9));
  return [node.x + dx * t, node.y + dy * t];
}

function curve(A, B, bend) {
  const mx = (A.x + B.x) / 2, my = (A.y + B.y) / 2;
  const dx = B.x - A.x, dy = B.y - A.y, len = Math.hypot(dx, dy) || 1;
  const cx = mx + (-dy / len) * bend, cy = my + (dx / len) * bend;
  const [sx, sy] = boundary(A, cx, cy, 2);
  const [ex, ey] = boundary(B, cx, cy, 5);
  return bend ? `M ${sx} ${sy} Q ${cx} ${cy} ${ex} ${ey}` : `M ${sx} ${sy} L ${ex} ${ey}`;
}

function edgePath(a, b, opts = {}) {
  const A = NODES[a], B = NODES[b];
  if (opts.route === "under") {
    const y = 468, top = B.y + B.h / 2 + 4;
    return `M ${A.x} ${A.y + A.h / 2} V ${y - 14} Q ${A.x} ${y} ${A.x + 14} ${y} H ${B.x - 14} Q ${B.x} ${y} ${B.x} ${y - 14} V ${top}`;
  }
  if (opts.route === "bus") {
    const x0 = A.x + A.w / 2, bx = 918, by = -4, r = 12, top = B.y - B.h / 2 - 5;
    return `M ${x0} ${A.y} H ${bx - r} Q ${bx} ${A.y} ${bx} ${A.y - r} V ${by + r} Q ${bx} ${by} ${bx - r} ${by} ` +
      `H ${B.x + r} Q ${B.x} ${by} ${B.x} ${by + r} V ${top}`;
  }
  return curve(A, B, opts.bend || 0);
}

function arrowDefs(root, prefix) {
  const defs = s("defs");
  for (const [id, fill] of [["dim", null], ["ok", null], ["warn", "#e7b64a"], ["bad", "#f2706a"]]) {
    const marker = s("marker", { id: `${prefix}-${id}`, viewBox: "0 0 10 10", refX: "8", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" });
    const path = s("path", { d: "M 0 0 L 10 5 L 0 10 z", class: id === "ok" ? "g-arrow lit" : "g-arrow" });
    if (fill) path.setAttribute("fill", fill);
    marker.append(path);
    defs.append(marker);
  }
  root.append(defs);
}

function buildGraph() {
  const root = $("#graph");
  root.replaceChildren();
  arrowDefs(root, "arr");
  root.append(s("text", { x: 810, y: 262, class: "g-group-label", "text-anchor": "middle", text: "Read tools" }));
  root.append(s("text", { x: 1105, y: 92, class: "g-group-label", "text-anchor": "middle", text: "Service level" }));
  root.append(s("text", { x: 1435, y: 62, class: "g-group-label", "text-anchor": "middle", text: "Human review" }));
  const edgeLayer = s("g"), nodeLayer = s("g");
  root.append(edgeLayer, nodeLayer);
  graph.edges.clear();
  graph.nodes.clear();
  graph.edgeLayer = edgeLayer;
  for (const [a, b, opts] of EDGES) addEdge(a, b, opts, false);
  for (const [id, n] of Object.entries(NODES)) {
    const g = s("g", { class: `g-node${n.term ? " term" : ""}`, "data-node": id });
    const rx = n.term ? 23 : 10;
    g.append(s("rect", { class: "halo", x: n.x - n.w / 2, y: n.y - n.h / 2, width: n.w, height: n.h, rx }));
    g.append(s("rect", { class: "box", x: n.x - n.w / 2, y: n.y - n.h / 2, width: n.w, height: n.h, rx }));
    g.append(s("text", { x: n.x, y: n.sub ? n.y - 9 : n.y, text: n.label }));
    let sub = null;
    if (n.sub) {
      sub = s("text", { x: n.x, y: n.y + 14, class: "sub", text: "" });
      g.append(sub);
    }
    nodeLayer.append(g);
    graph.nodes.set(id, { g, sub });
  }
}

function addEdge(a, b, opts, dynamic) {
  if (!NODES[a] || !NODES[b]) return null;
  const path = s("path", { d: edgePath(a, b, opts || {}), class: `g-edge${dynamic ? " dyn" : ""}`, "marker-end": "url(#arr-dim)" });
  graph.edgeLayer.append(path);
  const entry = { path, dynamic };
  graph.edges.set(`${a}>${b}`, entry);
  return entry;
}

function renderGraph(view) {
  const states = (view && view.node_state) || {};
  const finished = view && view.finished;
  const path = (view && view.path) || [];
  const lit = new Set(((view && view.edges) || []).map(([a, b]) => `${a}>${b}`));
  const fresh = !finished && path.length > 1 ? `${path[path.length - 2]}>${path[path.length - 1]}` : null;
  for (const key of lit) if (!graph.edges.has(key)) { const [a, b] = key.split(">"); addEdge(a, b, {}, true); }
  for (const [key, entry] of graph.edges) {
    const on = lit.has(key);
    const target = key.split(">")[1];
    const tone = on ? (states[target] === "bad" ? "bad" : states[target] === "warn" ? "warn" : "ok") : null;
    entry.path.setAttribute("class", `g-edge${entry.dynamic ? " dyn" : ""}${on ? ` lit ${tone}` : ""}${key === fresh ? " fresh" : ""}`);
    entry.path.setAttribute("marker-end", `url(#arr-${on ? tone : "dim"})`);
  }
  const toolCounts = { tool_logs: 0, tool_metrics: 0, tool_runbooks: 0 };
  for (const step of S.steps) if (step.event === "tool" && step.node in toolCounts) toolCounts[step.node] += 1;
  for (const [id, { g, sub }] of graph.nodes) {
    const tone = states[id];
    const classes = ["g-node"];
    if (NODES[id].term) classes.push("term");
    if (tone) classes.push("visited", tone);
    if (view && view.active === id) classes.push("active");
    if (finished && !(view && view.awaiting_review)) classes.push("done");
    if (finished && !tone) classes.push("skipped");
    g.setAttribute("class", classes.join(" "));
    if (sub && id === "review") {
      sub.textContent = !view ? "" : view.awaiting_review ? "a person decides" : view.review ? `by ${view.review.reviewer}` : "";
    } else if (sub) {
      const n = id === "model" ? (view ? view.model_used : 0) : toolCounts[id];
      sub.textContent = view ? `${n} call${n === 1 ? "" : "s"}` : "";
    }
  }
}

/* ------------------------------------------------------------------ meters and header */
function renderMeter(prefix, used, max) {
  const total = max || (prefix === "model" ? 10 : 8);
  const cells = $(`#meter-${prefix}-cells`);
  if (cells.children.length !== total) {
    cells.replaceChildren(...Array.from({ length: total }, () => h("div", { class: "cell" })));
  }
  [...cells.children].forEach((cell, i) => cell.classList.toggle("on", i < used));
  $(`#meter-${prefix}-val`).textContent = `${used}/${total}`;
  $(`#meter-${prefix}`).classList.toggle("full", used >= total);
}

function setChip(id, text, tone) {
  const chip = $(id);
  chip.hidden = !text;
  chip.classList.remove("ok", "warn", "bad", "pending");
  if (tone) chip.classList.add(tone);
  chip.textContent = text || "";
}

function renderHeader() {
  const v = S.view;
  setChip("#chip-agent", v && v.agent_version ? `agent ${v.agent_version}` : null);
  if (v && v.model) setChip("#chip-model", `model ${v.model}`);
  else if (v && v.finished && v.model_used === 0) setChip("#chip-model", "model not called");
  else if (S.mode === "live" && S.check && S.check.model) setChip("#chip-model", `model ${S.check.model}`);
  else setChip("#chip-model", null);
  if (!v) setChip("#chip-level", null);
  else if (v.service_level) setChip("#chip-level", v.service_level, LEVEL_TONE[v.service_level]);
  else if (v.finished) setChip("#chip-level", v.status, "bad");
  else setChip("#chip-level", "running", "pending");
  $("#chip-gateway").hidden = S.mode !== "live";
}

function renderGateway() {
  const chip = $("#chip-gateway");
  chip.classList.remove("ok", "warn", "bad", "pending");
  const c = S.check;
  let text;
  if (!c) { chip.classList.add("pending"); text = "gateway: checking"; }
  else if (c.ok) { chip.classList.add("ok"); text = `gateway OK${c.latency ? ` · ${c.latency}` : ""}`; }
  else if (c.reason === "no .env file") { chip.classList.add("warn"); text = "gateway: no .env"; }
  else { chip.classList.add("bad"); text = "gateway unreachable"; }
  $("#gateway-text").textContent = text;
}

async function runCheck(refresh) {
  S.check = null;
  renderGateway();
  try { S.check = await getJSON(`/api/llm-check${refresh ? "?refresh=1" : ""}`); }
  catch { S.check = { ok: false, reason: "check failed" }; }
  renderGateway();
  renderHeader();
}

/* ------------------------------------------------------------------ panels */
// Every panel is cleared together, and the session number changes, so frames from an
// earlier run or replay that arrive late are dropped instead of mixed in.
function resetPanels() {
  S.session += 1;
  clearTimeout(S.replay.timer);
  S.replay.playing = false;
  S.view = null;
  S.steps = [];
  $("#timeline").replaceChildren();
  $("#timeline-empty").hidden = false;
  $("#step-count").textContent = "";
  $("#report").replaceChildren(h("div", { class: "empty", text: "No run loaded." }));
  $("#report-meta").textContent = "";
  renderMeter("model", 0, 10);
  renderMeter("tool", 0, 8);
  renderGraph(null);
  consoleReset();
  renderHeader();
  updateReplayPos();
}

function applyFrame(step, view, session) {
  if (session !== S.session) return;
  if (S.view && S.view.run_id && view.run_id && S.view.run_id !== view.run_id) return;
  S.steps.push(step);
  appendStep(step);
  S.view = view;
  renderGraph(view);
  renderMeter("model", view.model_used, view.model_max);
  renderMeter("tool", view.tool_used, view.tool_max);
  renderHeader();
  renderReport(view);
  $("#step-count").textContent = `${view.event_count} event${view.event_count === 1 ? "" : "s"}`;
}

function chip(id, opts = {}) {
  const { onclick, inferred, title } = opts;
  const cls = `eid${inferred ? " inferred" : ""}`;
  return onclick ? h("button", { type: "button", class: cls, title, onclick }, id) : h("span", { class: cls, title }, id);
}

function appendStep(step) {
  $("#timeline-empty").hidden = true;
  const ids = step.evidence_ids || [];
  const shown = ids.slice(0, 6);
  const chips = shown.map((id) => chip(id));
  if (ids.length > shown.length) chips.push(h("span", { class: "eid more" }, `+${ids.length - shown.length}`));
  const clipped = step.evidence_count !== null && step.evidence_count !== undefined && step.evidence_count > ids.length;
  const detail = h("div", { class: "step-detail", hidden: true },
    clipped ? h("span", { class: "hint", text: `First ${ids.length} of ${step.evidence_count} items shown.` }) : null,
    h("pre", { class: "mono", text: step.detail }));
  const row = h("button", { type: "button", class: "step-row", "aria-expanded": "false" },
    h("span", { class: "step-idx", text: `#${String(step.index).padStart(2, "0")}` }),
    h("span", { class: "step-time", text: step.elapsed_ms !== null && step.elapsed_ms !== undefined ? `+${secs(step.elapsed_ms)}` : "" }),
    h("span", {},
      h("div", { class: "step-title", text: step.title }),
      step.args ? h("div", { class: "step-args", text: step.args }) : null,
      step.errors && step.errors.length ? h("div", { class: "step-errors", text: step.errors.join("; ") }) : null,
      chips.length ? h("div", { class: "step-chips" }, chips) : null),
    h("span", { class: "step-dur", text: step.duration_ms !== null && step.duration_ms !== undefined ? `${Math.round(step.duration_ms)} ms` : "" }));
  row.addEventListener("click", () => {
    detail.hidden = !detail.hidden;
    row.setAttribute("aria-expanded", String(!detail.hidden));
  });
  const li = h("li", { class: `step ${step.tone}`, id: `step-${step.index}` }, row, detail);
  const list = $("#timeline");
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  list.append(li);
  if (atBottom) list.scrollTop = list.scrollHeight;
}

function focusStep(located) {
  const li = document.getElementById(`step-${located.step}`);
  if (!li) return;
  const list = $("#timeline");
  list.scrollTop = li.offsetTop - list.offsetTop - list.clientHeight / 3;
  li.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  li.classList.remove("flash");
  void li.offsetWidth;
  li.classList.add("flash");
}

function notStored() {
  $("#report").replaceChildren(h("div", { class: "empty", text: "Report not stored in this trace." }));
  $("#report-meta").textContent = "";
}

function renderReport(v) {
  const root = $("#report");
  if (!v.finished) {
    root.replaceChildren(h("div", { class: "empty", text: "Running." }));
    $("#report-meta").textContent = "";
    return;
  }
  if (!v.report_stored && !v.refusal) { notStored(); return; }
  $("#report-meta").textContent = v.evidence_count !== null && v.evidence_count !== undefined ? `${v.evidence_count} evidence items collected` : "";
  const out = [];
  const tone = LEVEL_TONE[v.service_level] || "bad";
  out.push(h("div", { class: "status-row" },
    h("span", { class: `badge ${v.service_level ? tone : "neutral"}`, text: v.service_level || "NO LEVEL" }),
    h("span", { class: "mono", text: v.status })));

  if (v.refusal) {
    const r = v.refusal;
    out.push(h("div", { class: "refusal-card" },
      h("dl", { class: "kv" },
        h("dt", { text: "Will not" }), h("dd", { text: r.will_not || "" }),
        h("dt", { text: "Why" }), h("dd", { text: r.why || "" }),
        h("dt", { text: "Instead" }), h("dd", { text: r.instead || "" }),
        h("dt", { text: "Handoff" }), h("dd", { class: "mono", text: r.handoff || "" }),
        v.scope_gate ? h("dt", { text: "Refused by" }) : null,
        v.scope_gate ? h("dd", { text: refusedBy(v.scope_gate) }) : null)));
    if (v.model_used === 0 && v.tool_used === 0) out.push(h("p", { class: "foot-note", text: "No model or tool calls." }));
  }

  const report = v.report;
  if (report) out.push(...reviewBlocks(v));
  if (v.missing && v.missing.length) {
    const sourceMissing = (v.missing_sources && v.missing_sources.length) || (v.disabled_sources && v.disabled_sources.length);
    out.push(h("div", { class: "callout warn" },
      h("div", { class: "callout-title", text: `Missing: ${v.missing.join(", ")}` }),
      sourceMissing ? h("p", { text: "Source unavailable for this run; the conclusion does not use it." }) : null,
      v.status === "budget_exceeded" && v.reason ? h("p", { text: v.reason }) : null));
  }
  if (!report && !v.refusal && v.reason) {
    out.push(h("div", { class: "callout bad" }, h("div", { class: "callout-title", text: v.status }), h("p", { text: v.reason })));
  }

  if (report) {
    const conf = typeof report.confidence === "number" ? report.confidence : null;
    const confBar = h("div", { class: "conf-bar" }, h("div"));
    if (conf !== null) confBar.firstChild.style.width = `${Math.max(0, Math.min(1, conf)) * 100}%`;
    out.push(h("dl", { class: "kv" },
      h("dt", { text: "Status" }), h("dd", { class: "mono", text: report.status }),
      h("dt", { text: "Family" }), h("dd", { class: "mono", text: report.family }),
      h("dt", { text: "Confidence" }), h("dd", {}, h("div", { class: "conf" }, confBar, h("span", { class: "mono", text: conf === null ? "" : String(conf) }))),
      h("dt", { text: "Summary" }), h("dd", { text: report.summary || "" }),
      h("dt", { text: "Root cause" }), h("dd", { text: report.root_cause || "" })));
    const cites = report.cited_evidence || [];
    if (cites.length) {
      out.push(h("div", { class: "section-label", text: `Cited evidence (${cites.length})` }));
      out.push(h("ul", { class: "cites" }, cites.map((c) => {
        const located = v.evidence_steps && v.evidence_steps[c.evidence_id];
        const title = located ? `Step #${located.step}` : "Not in this trace";
        return h("li", {}, chip(c.evidence_id, { inferred: located && located.match !== "exact", title, onclick: located ? () => focusStep(located) : null }),
          h("span", { text: c.reason || "" }));
      })));
    }
    if (report.timeline && report.timeline.length) {
      out.push(h("div", { class: "section-label", text: "Timeline" }));
      out.push(h("ul", { class: "plain-list" }, report.timeline.map((t) => h("li", { text: t }))));
    }
    if (report.next_steps && report.next_steps.length) {
      out.push(h("div", { class: "section-label", text: "Next checks" }));
      out.push(h("ul", { class: "plain-list" }, report.next_steps.map((t) => h("li", { text: t }))));
    }
  }
  root.replaceChildren(...out);
}

function refusedBy(g) {
  if (g.gate !== "semantic") return "keyword rules (scope check, step 1)";
  const near = g.nearest && g.nearest.length ? `; closest examples: ${g.nearest.map((t) => `"${t}"`).join(", ")}` : "";
  return `meaning check (scope check, step 2, live only)${near}`;
}

/* ------------------------------------------------------------------ human review */
// FULL and PARTIAL drafts pause for a person. Live and offline runs can be decided here;
// a replay is read-only and shows the command instead.
function reviewBlocks(v) {
  const who = v.review && v.review.reviewer;
  const sha = v.report_sha256 ? `SHA-256 ${v.report_sha256.slice(0, 12)}…` : "";
  if (v.status === "exported") {
    return [h("div", { class: "draft-banner approved" },
      h("span", { text: `APPROVED by ${who || "a reviewer"}, exported` }),
      h("span", { class: "mono", text: v.export_path || "" }))];
  }
  if (v.status === "rejected") {
    return [h("div", { class: "callout warn" },
      h("div", { class: "callout-title", text: `Rejected by ${who || "a reviewer"}. Nothing was exported.` }),
      v.review && v.review.reason ? h("p", { text: v.review.reason }) : null)];
  }
  if (v.status === "review_expired" || v.status === "export_blocked") {
    return [h("div", { class: "callout bad" },
      h("div", { class: "callout-title", text: v.status === "review_expired" ? "Review expired. Nothing was exported." : "Export blocked. Nothing was exported." }),
      v.reason ? h("p", { text: v.reason }) : null)];
  }
  if (!v.awaiting_review) return [h("div", { class: "draft-banner" }, h("span", { text: "DRAFT: requires human review, unapproved" }))];
  const banner = h("div", { class: "draft-banner" }, h("span", { text: "AWAITING HUMAN REVIEW: unapproved draft" }), h("span", { class: "mono", text: sha }));
  if (S.mode === "replay") {
    return [banner, h("p", { class: "foot-note mono", text: `Recorded run. Decide with: triage review ${v.run_id} --reviewer NAME --decision approve|reject` })];
  }
  return [banner, reviewForm(v)];
}

function reviewForm(v) {
  const reviewer = h("input", { id: "review-name", type: "text", maxlength: "80", autocomplete: "name", spellcheck: "false" });
  reviewer.value = localStorage.getItem("triage-reviewer") || "";
  const reason = h("textarea", { id: "review-reason", rows: "2", maxlength: "500" });
  const note = h("p", { class: "review-error", role: "alert", hidden: true });
  const approve = h("button", { type: "button", class: "btn approve" }, "Approve and export");
  const reject = h("button", { type: "button", class: "btn reject" }, "Reject");
  const submit = (decision) => sendReview(v.run_id, decision, { reviewer, reason, note, buttons: [approve, reject] });
  approve.addEventListener("click", () => submit("approve"));
  reject.addEventListener("click", () => submit("reject"));
  return h("div", { class: "review-form" },
    h("label", { class: "field" }, h("span", { class: "label", text: "Reviewer" }), reviewer),
    h("label", { class: "field" }, h("span", { class: "label", text: "Reason (required to reject)" }), reason),
    h("p", { class: "hint", text: "The decision applies to this exact report (its SHA-256). Approving writes it to output/reports/; nothing else is changed." }),
    note,
    h("div", { class: "btn-row review-buttons" }, approve, reject));
}

async function sendReview(runId, decision, f) {
  const fail = (text, focus) => { f.note.textContent = text; f.note.hidden = false; if (focus) focus.focus(); };
  const reviewer = f.reviewer.value.trim();
  const reason = f.reason.value.trim();
  if (!reviewer) return fail("Enter the reviewer's name.", f.reviewer);
  if (decision === "reject" && !reason) return fail("A reason is required to reject.", f.reason);
  if (S.running) return fail("Another run is in progress.");
  localStorage.setItem("triage-reviewer", reviewer);
  const session = S.session;
  f.note.hidden = true;
  for (const b of f.buttons) b.disabled = true;
  setRunning(true);
  let data;
  try {
    const res = await fetch("/api/review", {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_id: runId, decision, reviewer, reason }),
    });
    data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
  } catch (err) {
    setRunning(false);
    for (const b of f.buttons) b.disabled = false;
    return fail(`Not recorded: ${err.message}`);
  }
  setRunning(false);
  if (session !== S.session) return;
  if (data.exit_code === 2) {
    for (const b of f.buttons) b.disabled = false;
    return fail(data.error || "Nothing to decide for this run.");
  }
  for (const step of data.steps) applyFrame(step, data.view, session);
  if (!data.steps.length) { S.view = data.view; renderGraph(data.view); renderHeader(); renderReport(data.view); }
  setVerdict(data.verdict, data.exit_code, `${data.elapsed_s} s`);
  loadTraces();
}

/* ------------------------------------------------------------------ console */
function consoleReset() {
  const v = $("#verdict");
  v.className = "verdict mono";
  v.replaceChildren();
  v.hidden = true;
  $("#console-log").textContent = "";
  $("#console-details").hidden = true;
  $("#console-meta").textContent = "";
  $("#console").hidden = true;
}

function progressLine(line) {
  const log = $("#console-log");
  log.textContent += `${line}\n`;
  log.scrollTop = log.scrollHeight;
  $("#console-details").hidden = false;
  $("#console").hidden = false;
}

function setVerdict(text, exitCode, extra, forcedTone) {
  const v = $("#verdict");
  const keyword = (text || "").split(" ")[0];
  const tone = forcedTone || { SUCCESS: "ok", BLOCKED: "warn", REFUSED: "warn", REJECTED: "warn", FAILED: "bad" }[keyword] || (exitCode === 0 ? "ok" : "bad");
  v.className = `verdict mono ${tone}`;
  const second = [exitCode === undefined ? null : `exit code ${exitCode}`, extra].filter(Boolean).join("  ·  ");
  v.replaceChildren(...[h("span", { text: text || "No verdict line on stdout." }), second ? h("span", { class: "exit", text: second }) : null].filter(Boolean));
  v.hidden = false;
  $("#console").hidden = false;
}

/* ------------------------------------------------------------------ live and offline */
async function startRun() {
  if (S.running) return;
  const incident = $("#incident").value;
  const question = $("#question").value.trim();
  if (!question) { $("#question").focus(); return; }
  const params = new URLSearchParams({ mode: S.mode, incident, question });
  for (const btn of document.querySelectorAll("#sources .toggle")) {
    if (btn.getAttribute("aria-pressed") === "true") params.append("disable", btn.dataset.source);
  }
  resetPanels();
  const session = S.session;
  setRunning(true);
  let res;
  try {
    res = await fetch(`/api/run?${params}`, { cache: "no-store" });
  } catch {
    setVerdict("Could not reach the UI server.");
    setRunning(false);
    return;
  }
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).error || msg; } catch { /* keep status text */ }
    setVerdict(`Not started: ${msg}`);
    setRunning(false);
    return;
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finished = false;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        let event = "message", data = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event: ")) event = line.slice(7);
          else if (line.startsWith("data: ")) data += line.slice(6);
        }
        if (!data || session !== S.session) continue;
        finished = handleRunEvent(event, JSON.parse(data), session) || finished;
      }
    }
  } catch {
    progressLine("stream closed unexpectedly");
  }
  if (!finished && session === S.session) setVerdict("Stream ended without a result.");
  setRunning(false);
  loadTraces();
}

function handleRunEvent(event, data, session) {
  if (event === "progress") {
    progressLine(data.line);
  } else if (event === "step") {
    applyFrame(data.step, data.view, session);
  } else if (event === "failed") {
    setVerdict(data.error);
    return true;
  } else if (event === "done") {
    const extra = [data.timed_out ? `stopped after ${S.config.timeout_s} s` : null,
      `${data.elapsed_s} s`, data.source === "progress" ? "from progress lines" : null].filter(Boolean).join("  ·  ");
    setVerdict(data.verdict, data.exit_code, extra);
    if (S.view && S.view.finished === false) notStored();
    return true;
  }
  return false;
}

function setRunning(on) {
  S.running = on;
  $("#run-btn").disabled = on;
  $("#run-btn").textContent = on ? "Running" : runLabel();
  for (const b of document.querySelectorAll("#mode-seg button, .preset")) b.disabled = on;
  clearInterval(S.runTimer);
  if (on) {
    $("#console").hidden = false;
    S.runStarted = performance.now();
    S.runTimer = setInterval(() => {
      $("#console-meta").textContent = `${((performance.now() - S.runStarted) / 1000).toFixed(1)} s / ${S.config.timeout_s} s`;
    }, 200);
  }
}

const runLabel = () => (S.mode === "offline" ? "Run offline" : "Run live");

/* ------------------------------------------------------------------ replay */
async function loadTraces() {
  const select = $("#trace-select");
  const current = select.value;
  let items = [];
  try { items = await getJSON("/api/traces"); } catch { return; }
  const groups = { evaluation: h("optgroup", { label: "Evaluation traces" }), logs: h("optgroup", { label: "Local runs" }) };
  for (const item of items) groups[item.group].append(h("option", { value: item.id, text: item.label }));
  select.replaceChildren(...Object.values(groups).filter((g) => g.children.length));
  if (current && items.some((i) => i.id === current)) select.value = current;
}

async function loadReplay(id, autoplay) {
  resetPanels();
  const r = S.replay;
  r.id = id;
  r.frames = [];
  r.gaps = [];
  r.idx = 0;
  updateReplayPos();
  if (!id) return;
  const session = S.session;
  try {
    const data = await getJSON(`/api/replay?id=${encodeURIComponent(id)}`);
    if (session !== S.session || r.id !== id) return;
    r.frames = data.frames;
    r.gaps = data.gaps_ms;
  } catch (err) {
    setVerdict(`Could not load trace: ${err.message}`, undefined, null, "bad");
  }
  updateReplayPos();
  if (autoplay) togglePlay();
}

function updateReplayPos() {
  const r = S.replay;
  const n = r.frames.length;
  $("#replay-bar").style.width = n ? `${(r.idx / n) * 100}%` : "0";
  $("#replay-pos").textContent = n ? `event ${r.idx} of ${n}` : "";
  $("#play-btn").textContent = r.playing ? "Pause" : (r.idx >= n && n ? "Play again" : (r.idx > 0 ? "Resume" : "Play"));
}

function pauseReplay() {
  clearTimeout(S.replay.timer);
  S.replay.playing = false;
  updateReplayPos();
}

function replayTick(session) {
  const r = S.replay;
  if (!r.playing || session !== S.session) return;
  if (r.idx >= r.frames.length) {
    r.playing = false;
    const v = S.view;
    if (v && v.finished) {
      setVerdict([v.status, v.service_level].filter(Boolean).join(" · "), undefined, null, LEVEL_TONE[v.service_level] || "bad");
    } else {
      notStored();
    }
    updateReplayPos();
    return;
  }
  const frame = r.frames[r.idx];
  applyFrame(frame.step, frame.view, session);
  if (frame.step.progress) progressLine(frame.step.progress);
  r.idx += 1;
  updateReplayPos();
  const gap = r.idx < r.frames.length ? r.gaps[r.idx] : 0;
  r.timer = setTimeout(() => replayTick(session), gap);
}

function togglePlay() {
  const r = S.replay;
  if (!r.frames.length) return;
  if (r.playing) { pauseReplay(); return; }
  if (r.idx === 0 || r.idx >= r.frames.length) {
    resetPanels();
    r.idx = 0;
  }
  r.playing = true;
  updateReplayPos();
  replayTick(S.session);
}

function restartReplay() {
  const r = S.replay;
  if (!r.frames.length) return;
  resetPanels();
  r.idx = 0;
  r.playing = true;
  updateReplayPos();
  replayTick(S.session);
}

function playTrace(id) {
  const select = $("#trace-select");
  select.value = id;
  window.scrollTo({ top: 0, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  loadReplay(id, true);
}

/* ------------------------------------------------------------------ test cases */
async function loadResults() {
  try { S.results.files = await getJSON("/api/results"); } catch { return; }
  const select = $("#results-select");
  select.replaceChildren(...S.results.files.map((f) => h("option", { value: f.name, text: f.label })));
  const base = S.results.files.find((f) => f.baseline) || S.results.files[0];
  if (base) { select.value = base.name; loadCases(base.name); }
}

async function loadCases(name) {
  S.results.name = name;
  S.results.open = new Set();
  try {
    const data = await getJSON(`/api/cases?file=${encodeURIComponent(name)}`);
    if (S.results.name !== name) return;
    S.results.data = data;
    renderCases();
  } catch (err) {
    $("#cases-body").replaceChildren(h("tr", {}, h("td", { colspan: 6, class: "muted", text: `Could not load: ${err.message}` })));
  }
}

const BADGE_TONE = { PASS: "ok", FAIL: "bad", PARTIAL: "warn", "NOT RUN": "neutral" };

function renderStrip(d) {
  const sm = d.summary, f = d.file;
  const items = [];
  items.push(h("div", { class: `strip-item ${f.partial ? "warn" : ""}` },
    h("div", { class: "k", text: f.partial ? "Partial run" : "Coverage" }),
    h("div", { class: "v", text: `${f.cases_covered} of ${f.suite_cases} cases` }),
    h("div", { class: "s", text: f.agent_version === "v1" ? "agent v1 (earlier version)" : `agent ${f.agent_version} · ${f.reps} reps` })));
  items.push(h("div", { class: "strip-item" },
    h("div", { class: "k", text: "Runs passed" }),
    h("div", { class: "v", text: `${sm.runs_passed}/${sm.runs_total}` })));
  if (sm.diagnosis && sm.diagnosis.wilson95) {
    items.push(h("div", { class: "strip-item" },
      h("div", { class: "k", text: "Diagnosis runs passed" }),
      h("div", { class: "v", text: `${sm.diagnosis.k}/${sm.diagnosis.n}` }),
      h("div", { class: "s", text: `95% Wilson ${pct(sm.diagnosis.wilson95[0], 1)} – ${pct(sm.diagnosis.wilson95[1], 1)}` })));
  }
  const mp = sm.must_pass;
  items.push(h("div", { class: `strip-item ${mp.failed_cases.length ? "bad" : "ok"}` },
    h("div", { class: "k", text: "Must-pass" }),
    h("div", { class: "v", text: `${mp.passed}/${mp.total}` }),
    mp.failed_cases.length ? h("div", { class: "s", text: `failed: ${mp.failed_cases.join(", ")}` }) : null));
  if (!sm.cross_check_ok) {
    items.push(h("div", { class: "strip-item bad" }, h("div", { class: "k", text: "Summary check" }),
      h("div", { class: "s", text: sm.cross_check_notes.join("; ") })));
  }
  $("#cases-strip").replaceChildren(...items);
}

function caseDetail(c) {
  const parts = [];
  const header = c.total
    ? h("div", { class: "case-head" },
      h("span", { class: "muted", text: `Suite result for this case (${c.total} run${c.total === 1 ? "" : "s"})` }),
      h("span", { class: "dots" }, c.runs.map((r) => h("span", { class: `dot ${r.passed ? "ok" : "bad"}`, title: `run ${r.rep}: ${r.code}` }))))
    : h("div", { class: "case-head muted", text: "Not run in this results file." });
  parts.push(header);
  if (c.note) parts.push(h("p", { class: "case-note", text: c.note }));
  if (c.total) {
    const labels = c.runs[0].checks.map((k) => [k.label, k.expected]);
    parts.push(h("div", { class: "table-wrap" }, h("table", { class: "checks" },
      h("thead", {}, h("tr", {}, h("th", { text: "Check" }), h("th", { text: "Expected" }),
        c.runs.map((r) => h("th", { text: `Run ${r.rep}` })))),
      h("tbody", {}, labels.map(([label, expected], i) => h("tr", {},
        h("td", { text: label }), h("td", { class: "mono", text: expected }),
        c.runs.map((r) => {
          const k = r.checks[i];
          return h("td", { class: `check ${k.state}` }, mark(k.state), h("span", { class: "mono", text: k.actual }));
        })))))));
  }
  if (c.saved_traces.length) {
    parts.push(h("div", { class: "saved" }, c.saved_traces.map((t) => h("div", { class: "saved-row" },
      h("button", { type: "button", class: "btn small", onclick: () => playTrace(t.trace) }, "Replay this run"),
      h("span", { class: "muted", text: t.in_this_file
        ? `run ${t.rep} in this file: ${t.passed ? "PASS" : "FAIL"} (${t.code})`
        : `saved run from ${fileLabel(t.file)}, run ${t.rep}: ${t.passed ? "PASS" : "FAIL"} (${t.code})` })))));
  } else {
    parts.push(h("p", { class: "muted", text: "No trace saved for this case." }));
  }
  return h("tr", { class: "case-detail" }, h("td", { colspan: 6 }, parts));
}

function fileLabel(name) {
  const f = S.results.files.find((x) => x.name === name);
  return f ? f.label.split(" · ")[0] + " results" : name;
}

function renderCases() {
  const d = S.results.data;
  if (!d) return;
  renderStrip(d);
  const rows = [];
  for (const c of d.cases) {
    const open = S.results.open.has(c.id);
    const extra = [];
    if (c.expected_rule) extra.push(h("span", { class: "code-pill", text: `rule ${c.expected_rule}` }));
    if (c.disable_sources) extra.push(h("span", { class: "code-pill", text: `${c.disable_sources.join(", ")} off` }));
    const failed = Object.entries(c.failed_codes).map(([code, n]) => h("span", { class: "code-pill bad", text: `${code} ${n}` }));
    const row = h("tr", { class: `case-row${open ? " open" : ""}`, tabindex: "0", "aria-expanded": String(open) },
      h("td", { class: "mono", text: c.id }),
      h("td", { text: c.kind }),
      h("td", {}, h("span", { text: `“${c.question}”` }), extra.length ? h("div", { class: "case-extra" }, extra) : null),
      h("td", { text: c.must_pass ? "yes" : "no" }),
      h("td", { class: "num mono", text: c.total ? `${c.passed}/${c.total}` : "–" }),
      h("td", {}, h("span", { class: `badge ${BADGE_TONE[c.badge]}`, text: c.badge === "NOT RUN" ? "not run" : c.badge }), failed));
    const toggle = () => {
      if (S.results.open.has(c.id)) S.results.open.delete(c.id); else S.results.open.add(c.id);
      renderCases();
    };
    row.addEventListener("click", toggle);
    row.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });
    rows.push(row);
    if (open) rows.push(caseDetail(c));
  }
  $("#cases-body").replaceChildren(...rows);
}

/* ------------------------------------------------------------------ mode and form */
const MODE_NOTES = {
  live: "",
  offline: "Scripted model. Shows workflow, not accuracy. The scope check uses its keyword rules only; the meaning check runs in Live mode.",
  replay: "Recorded run. Nothing is re-run.",
};

function setMode(mode) {
  if (S.running) return;
  S.mode = mode;
  for (const b of document.querySelectorAll("#mode-seg button")) b.classList.toggle("active", b.dataset.mode === mode);
  $("#form-run").hidden = mode === "replay";
  $("#form-replay").hidden = mode !== "replay";
  $("#cases-card").hidden = mode !== "replay";
  $("#mode-note").textContent = MODE_NOTES[mode];
  $("#mode-note").hidden = !MODE_NOTES[mode];
  $("#run-btn").textContent = runLabel();
  resetPanels();
  S.replay.idx = 0;
  if (mode === "replay") {
    if (!S.results.data) loadResults();
    const id = $("#trace-select").value;
    if (id && id !== S.replay.id) loadReplay(id, false);
  }
  if (mode === "live" && !S.check) runCheck(false);
}

function applyPreset(p) {
  $("#incident").value = p.incident;
  $("#question").value = p.question;
  for (const btn of document.querySelectorAll("#sources .toggle")) {
    btn.setAttribute("aria-pressed", String(p.disable.includes(btn.dataset.source)));
  }
  for (const b of document.querySelectorAll(".preset")) b.classList.toggle("active", b.dataset.preset === p.id);
}

function buildForm() {
  const c = S.config;
  $("#incident").replaceChildren(...c.incidents.map((i) => h("option", { value: i.id, text: `${i.id}  ${i.title || ""}` })));
  $("#presets").replaceChildren(...c.presets.map((p) => h("button", {
    type: "button", class: "preset", "data-preset": p.id, title: `${p.incident}: ${p.question}`,
    onclick: () => applyPreset(p),
  }, h("b", { text: p.id }), h("span", { text: p.label.replace(/^\S+\s/, "") }))));
  $("#sources").replaceChildren(...c.sources.map((src) => h("button", {
    type: "button", class: "toggle", "data-source": src, "aria-pressed": "false",
    onclick: (e) => {
      const b = e.currentTarget;
      b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true"));
      for (const p of document.querySelectorAll(".preset")) p.classList.remove("active");
    },
  }, src)));
  $("#question").addEventListener("input", () => { for (const p of document.querySelectorAll(".preset")) p.classList.remove("active"); });
  applyPreset(c.presets[0]);
}

/* ------------------------------------------------------------------ evidence tab */
function ciBar(lo, hi, point, opts = {}) {
  const min = opts.min ?? 0, max = opts.max ?? 1;
  const pos = (x) => `${((Math.max(min, Math.min(max, x)) - min) / (max - min)) * 100}%`;
  const bar = h("div", { class: "ci", title: opts.title || "" }, h("div", { class: "axis" }));
  for (const t of opts.ticks || []) { const tick = h("div", { class: "tick" }); tick.style.left = pos(t); bar.append(tick); }
  if (opts.zero !== undefined) { const z = h("div", { class: "zero" }); z.style.left = pos(opts.zero); bar.append(z); }
  const range = h("div", { class: "range" });
  range.style.left = pos(lo);
  range.style.width = `calc(${pos(hi)} - ${pos(lo)})`;
  bar.append(range);
  if (opts.limit !== undefined) { const l = h("div", { class: "limit", title: "budget limit" }); l.style.left = pos(opts.limit); bar.append(l); }
  if (point !== null && point !== undefined) { const p = h("div", { class: "pt" }); p.style.left = pos(point); bar.append(p); }
  return bar;
}

function scale(labels) {
  return h("div", { class: "ci-scale" }, labels.map((l) => h("span", { text: l })));
}

const CODE_TONE = { OK: "ok", ABSTAINED: "warn", WRONG_DIAGNOSIS: "bad", NO_ANSWER: "bad" };
const codePills = (codes) => Object.entries(codes || {}).map(([k, n]) => h("span", { class: `code-pill ${CODE_TONE[k] || ""}`, text: `${k} ${n}` }));
const verdictTone = (v) => (v.startsWith("within") ? "ok" : v.startsWith("over") ? "bad" : "warn");
const signed = (x) => `${x > 0 ? "+" : x < 0 ? "−" : "±"}${Math.abs(x * 100).toFixed(0)}%`;
const baseName = (p) => p.split("/").pop();

async function loadEvidence() {
  if (S.evidenceLoaded) return;
  const root = $("#evidence");
  let d;
  try { d = await getJSON("/api/evidence"); } catch (err) {
    root.replaceChildren(h("div", { class: "empty", text: `Could not load results: ${err.message}` }));
    return;
  }
  S.evidenceLoaded = true;
  const ds = d.diagnosis_success || {};
  const lat = d.latency_s || {};
  const header = h("div", { class: "card" },
    h("div", { class: "card-head" },
      h("div", {}, h("h2", { text: `Baseline: agent ${d.agent_version}, ${d.reps} repetitions` }),
        h("div", { class: "source" }, "Source ", h("span", { class: "mono", text: baseName(d.source) })))),
    h("div", { class: "stats" },
      h("div", { class: "stat" }, h("div", { class: "k", text: "Runs" }), h("div", { class: "v", text: String(d.runs) })),
      h("div", { class: "stat" }, h("div", { class: "k", text: "Diagnosis success" }), h("div", { class: "v", text: `${ds.k}/${ds.n}  ${pct(ds.rate)}` }),
        h("div", { class: "s", text: ds.wilson95 ? `95% Wilson ${pct(ds.wilson95[0], 1)} – ${pct(ds.wilson95[1], 1)}` : "" })),
      h("div", { class: "stat" }, h("div", { class: "k", text: "Mean score" }), h("div", { class: "v", text: String(d.mean_score) }), h("div", { class: "s" }, codePills(d.codes))),
      h("div", { class: "stat" }, h("div", { class: "k", text: "Latency" }), h("div", { class: "v", text: `${lat.median} s` }), h("div", { class: "s", text: `median · p95 ${lat.p95} s · max ${lat.max} s` })),
      h("div", { class: "stat" }, h("div", { class: "k", text: "Must-pass failures" }), h("div", { class: "v", text: String((d.must_pass_failures || []).length) }))),
    h("p", { class: "note-callout" }, h("b", { text: `The ${d.diagnosis_cases} diagnosis cases are development cases, not held out.` })));

  const caseTable = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", { text: "Per-case results" }),
      h("span", { class: "hint", text: "Passed runs per case, 95% Wilson interval" })),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Case", "Kind", "Incident", "Passed", "95% interval", "Codes"].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
      h("tbody", {}, d.cases.map((c) => h("tr", {},
        h("td", { class: "mono", text: c.id }),
        h("td", {}, c.kind, c.must_pass ? h("span", { class: "code-pill", text: "must pass" }) : null),
        h("td", { class: "mono", text: c.incident_id || "" }),
        h("td", { class: "num mono", text: `${c.passed}/${c.n}` }),
        h("td", {}, ciBar(c.wilson95[0], c.wilson95[1], c.n ? c.passed / c.n : null,
          { ticks: [0, 0.5, 1], title: `${pct(c.wilson95[0], 1)} – ${pct(c.wilson95[1], 1)}` })),
        h("td", {}, codePills(c.codes))))),
      h("tfoot", {}, h("tr", {}, h("td", { colspan: 4 }), h("td", {}, scale(["0%", "50%", "100%"])), h("td"))))));

  const budgetCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", { text: "Failure budget" }),
      h("span", { class: "hint" }, "Limits from ", h("span", { class: "mono", text: d.budget_doc }))),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["#", "Item", "Budget", "Observed", "95% interval", "Verdict"].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
      h("tbody", {}, d.budget.map((b) => h("tr", {},
        h("td", { class: "mono", text: String(b.row) }),
        h("td", { text: b.label }),
        h("td", { class: "muted", text: b.budget_text || `≤ ${pct(b.max_rate)}` }),
        h("td", { class: "num mono", text: `${b.k}/${b.n}  ${pct(b.rate, 1)}` }),
        h("td", {}, ciBar(b.wilson95[0], b.wilson95[1], b.rate, { max: 0.3, limit: b.max_rate, ticks: [0, 0.1, 0.2, 0.3],
          title: `${pct(b.wilson95[0], 1)} – ${pct(b.wilson95[1], 1)}; limit ${pct(b.max_rate)}` })),
        h("td", {}, h("span", { class: `verdict-chip ${verdictTone(b.verdict)}`, text: b.verdict }))))),
      h("tfoot", {}, h("tr", {}, h("td", { colspan: 4 }), h("td", {}, scale(["0%", "15%", "30%"])), h("td"))))),
    h("p", { class: "hint", text: "Amber line: budget limit." }));

  let compareCard = null;
  const c = d.comparison;
  if (c) {
    const A = c.versions[c.a], B = c.versions[c.b];
    const rows = [
      ["Budget (model / tool calls)", `${A.budget.max_model_turns} / ${A.budget.max_tool_calls}`, `${B.budget.max_model_turns} / ${B.budget.max_tool_calls}`],
      ["Runs", A.runs, B.runs],
      ["Correct diagnosis", pct(A.success_rate), pct(B.success_rate)],
      ["Abstained", pct(A.abstained_rate), pct(B.abstained_rate)],
      ["Wrong diagnosis", pct(A.wrong_rate), pct(B.wrong_rate)],
      ["No answer", pct(A.no_answer_rate), pct(B.no_answer_rate)],
      ["Mean model calls", A.mean_model_calls, B.mean_model_calls],
      ["Mean tool calls", A.mean_tool_calls, B.mean_tool_calls],
      ["Mean tokens per run", Math.round(A.mean_tokens), Math.round(B.mean_tokens)],
      ["Mean latency (s)", A.mean_latency_s, B.mean_latency_s],
    ];
    const diffClass = (x) => (x > 0 ? "diff-pos" : x < 0 ? "diff-neg" : "diff-zero");
    compareCard = h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", { text: `${c.a} vs ${c.b} (${c.cases} diagnosis cases)` }),
        h("span", { class: "hint" }, "Source ", h("span", { class: "mono", text: baseName(c.source) }))),
      h("div", { class: "two-col" },
        h("div", {},
          h("div", { class: "big-diff" }, h("span", { class: "v", text: signed(c.mean_difference) }),
            h("span", {}, `paired difference in correct diagnosis (${c.b} − ${c.a}), per case`)),
          ciBar(c.bootstrap95[0], c.bootstrap95[1], c.mean_difference, { min: -1, max: 1, zero: 0, ticks: [-1, -0.5, 0.5, 1],
            title: `95% bootstrap interval ${signed(c.bootstrap95[0])} to ${signed(c.bootstrap95[1])}` }),
          scale(["−100%", "−50%", "0", "+50%", "+100%"]),
          h("p", {}, "95% bootstrap interval ", h("b", { class: "mono", text: `[${signed(c.bootstrap95[0])}, ${signed(c.bootstrap95[1])}]` }),
            ` · ${c.cases_better} better, ${c.cases_worse} worse, ${c.cases_same} same`),
          h("p", { class: "note-callout", text: c.caveat || "" }),
          h("div", { class: "table-wrap" }, h("table", {},
            h("thead", {}, h("tr", {}, h("th", { text: "Measure" }), h("th", { class: "num", text: c.a }), h("th", { class: "num", text: c.b }))),
            h("tbody", {}, rows.map(([k, a, b]) => h("tr", {}, h("td", { text: k }), h("td", { class: "num mono", text: String(a) }), h("td", { class: "num mono", text: String(b) }))))))),
        h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", { text: "Case" }), h("th", { class: "num", text: c.a }), h("th", { class: "num", text: c.b }), h("th", { class: "num", text: "Difference" }))),
          h("tbody", {}, Object.entries(c.per_case).map(([id, r]) => h("tr", {},
            h("td", { class: "mono", text: id }),
            h("td", { class: "num mono", text: r.a.toFixed(2) }),
            h("td", { class: "num mono", text: r.b.toFixed(2) }),
            h("td", { class: `num mono ${diffClass(r.diff)}`, text: `${r.diff > 0 ? "+" : r.diff < 0 ? "−" : "+"}${Math.abs(r.diff).toFixed(2)}` }))))))));
  }
  root.replaceChildren(h("div", { class: "ev-grid" }, header, budgetCard, caseTable, compareCard));
}

/* ------------------------------------------------------------------ guardrails tab */
const PY_KEYWORDS = new Set(("and as assert async await break class continue def del elif else except finally for " +
  "from global if import in is lambda nonlocal not or pass raise return try while with yield match case").split(" "));
const PY_CONSTANTS = new Set(["True", "False", "None", "self"]);
const PY_TOKEN = new RegExp([
  /(#[^\n]*)/.source,                                                   // 1 comment
  /([rRbBuUfF]{0,2}(?:"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)))/.source,     // 2 triple string
  /([rRbBuUfF]{0,2}(?:"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?))/.source, // 3 string
  /([A-Za-z_]\w*)/.source,                                              // 4 name
  /(\d[\d_]*(?:\.\d+)?)/.source,                                        // 5 number
].join("|"), "g");

// Split Python source into lines of {text, cls} tokens. Tokens may span lines (docstrings),
// so line breaks are only taken from the text itself: line N here is line N of the file.
function tokenizeLines(text) {
  const lines = [[]];
  let afterDef = false;
  const push = (chunk, cls) => {
    chunk.split("\n").forEach((part, i) => {
      if (i > 0) lines.push([]);
      if (part) lines[lines.length - 1].push({ text: part, cls });
    });
  };
  let last = 0;
  PY_TOKEN.lastIndex = 0;
  for (let m = PY_TOKEN.exec(text); m; m = PY_TOKEN.exec(text)) {
    if (m.index > last) push(text.slice(last, m.index), null);
    let cls = null;
    if (m[1] !== undefined) cls = "tok-com";
    else if (m[2] !== undefined || m[3] !== undefined) cls = "tok-str";
    else if (m[4] !== undefined) {
      if (afterDef) cls = "tok-def";
      else if (PY_KEYWORDS.has(m[4])) cls = "tok-kw";
      else if (PY_CONSTANTS.has(m[4])) cls = "tok-const";
    } else if (m[5] !== undefined) cls = "tok-num";
    afterDef = m[4] === "def" || m[4] === "class";
    push(m[0], cls);
    last = PY_TOKEN.lastIndex;
  }
  if (last < text.length) push(text.slice(last), null);
  if (text.endsWith("\n")) lines.pop();
  return lines;
}

let sourceLoaded = false;

function jumpToLine(n) {
  const row = document.getElementById(`src-L${n}`);
  if (!row) return;
  const view = $("#src-view");
  view.scrollIntoView({ block: "nearest" });
  view.scrollTop += row.getBoundingClientRect().top - view.getBoundingClientRect().top - view.clientHeight / 3;
  view.scrollLeft = 0;
  row.classList.remove("flash");
  void row.offsetWidth;
  row.classList.add("flash");
  clearTimeout(row._flash);
  row._flash = setTimeout(() => row.classList.remove("flash"), 1800);
}

async function loadSource() {
  if (sourceLoaded) return;
  const view = $("#src-view");
  const jumps = $("#src-jumps");
  let data;
  try {
    data = await getJSON("/api/source");
  } catch (err) {
    view.replaceChildren(h("div", { class: "empty", text: `Could not load the source: ${err.message}` }));
    return;
  }
  sourceLoaded = true;
  if (!data.found) {
    jumps.replaceChildren();
    view.replaceChildren(h("div", { class: "empty", text: "Source file not found" }));
    return;
  }
  const lines = tokenizeLines(data.text);
  const rows = lines.map((tokens, i) => h("div", { class: "src-line", id: `src-L${i + 1}` },
    h("span", { class: "ln", text: String(i + 1) }),
    h("span", { class: "code" }, tokens.map((t) => (t.cls ? h("span", { class: t.cls, text: t.text }) : t.text)))));
  view.replaceChildren(h("div", { class: "src-lines" }, rows));
  jumps.replaceChildren(...data.jumps.filter((j) => j.line <= lines.length).map((j) =>
    h("button", { type: "button", class: "src-jump", title: `Line ${j.line}`, onclick: () => jumpToLine(j.line) }, j.name)));
}

/* ------------------------------------------------------------------ tabs and boot */
const TABS = ["run", "evidence", "guardrails"];

function showTab(name) {
  for (const t of document.querySelectorAll(".tab")) {
    const on = t.dataset.tab === name;
    t.classList.toggle("active", on);
    t.setAttribute("aria-selected", String(on));
  }
  for (const panel of document.querySelectorAll(".tab-panel")) panel.hidden = panel.id !== `tab-${name}`;
  if (name === "evidence") loadEvidence();
  if (name === "guardrails") loadSource();
  if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
}

async function boot() {
  S.config = await getJSON("/api/config");
  buildGraph();
  buildForm();
  for (const t of document.querySelectorAll(".tab")) t.addEventListener("click", () => showTab(t.dataset.tab));
  for (const b of document.querySelectorAll("#mode-seg button")) b.addEventListener("click", () => setMode(b.dataset.mode));
  $("#run-btn").addEventListener("click", startRun);
  $("#play-btn").addEventListener("click", togglePlay);
  $("#restart-btn").addEventListener("click", restartReplay);
  $("#trace-select").addEventListener("change", (e) => loadReplay(e.target.value, false));
  $("#results-select").addEventListener("change", (e) => loadCases(e.target.value));
  $("#chip-gateway").addEventListener("click", () => runCheck(true));
  window.addEventListener("hashchange", () => {
    const name = location.hash.slice(1);
    if (TABS.includes(name)) showTab(name);
  });
  await loadTraces();
  setMode("live");
  const tab = location.hash.slice(1);
  showTab(TABS.includes(tab) ? tab : "run");
}

boot();
