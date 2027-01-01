#!/usr/bin/env python3
"""Build TRIPMATE-ARCHITECTURE.html: the mingrammer diagrams (out/*.svg) made interactive.

  python cloud/build_cloud.py            # assemble the page from out/*.svg, flows.json, steps.py and details.py
  python cloud/build_cloud.py --render   # first re-render the diagrams (architecture.py)

Changed only the wording (steps.py, details.py)? The plain command is enough. Changed a box, an arrow or a step
title (architecture.py)? Use --render. The build stops if steps.py and the diagrams' steps don't match.

The page is one self-contained file: the SVGs inline, each icon embedded once (base64), no network.
Rendering needs `pip install -r requirements-docs.txt` and graphviz (`dot`) on PATH.
"""
import base64
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
PAGE = ROOT / "TRIPMATE-ARCHITECTURE.html"


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def add_text(flows):
    """Join steps.py to the diagrams by diagram key and step title; stop on anything that doesn't match."""
    text = load("steps")
    problems = []
    for fl in flows:
        key = fl["key"]
        fl["intro"] = text.INTROS.get(key, "")
        if not fl["intro"]:
            problems.append(f"{key}: no intro in INTROS")
        mine = text.STEPS.get(key, {})
        for st in fl["steps"]:
            if st["t"] not in mine:
                problems.append(f"{key}: no text for the step '{st['t']}'")
            elif not mine[st["t"]]["what"]:
                problems.append(f"{key}: the step '{st['t']}' has an empty 'what'")
            else:
                st.update(mine[st["t"]])
        titles = {st["t"] for st in fl["steps"]}
        problems += [f"{key}: text for a step the diagram doesn't have: '{t}'" for t in mine if t not in titles]
    problems += [f"steps.py has a diagram key the diagrams don't: '{k}'" for k in text.STEPS
                 if k not in {fl["key"] for fl in flows}]
    if problems:
        sys.exit("steps.py doesn't match the diagrams (flows.json):\n  " + "\n  ".join(problems))


def clean_svg(svg, icons):
    svg = svg[svg.index("<svg"):]
    svg = re.sub(r"<!--.*?-->", "", svg, flags=re.S)

    def icon(m):
        path = pathlib.Path(m.group(1))
        key = path.as_posix().split("/resources/", 1)[-1]
        if key not in icons:
            icons[key] = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
        return f'data-icon="{key}"'

    return re.sub(r'xlink:href="([^"]+\.png)"', icon, svg)


def build():
    flows = json.loads((HERE / "flows.json").read_text(encoding="utf-8"))
    add_text(flows)
    icons = {}
    for fl in flows:
        fl["svg"] = clean_svg((HERE / "out" / f"{fl['file']}.svg").read_text(encoding="utf-8"), icons)
    data = {"flows": flows, "details": load("details").DETAILS, "icons": icons}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    PAGE.write_text(TEMPLATE.replace("/*__DATA__*/", blob), encoding="utf-8")
    ids = {n for fl in flows for st in fl["steps"] for e in st["e"] for n in e}
    ids |= {n for fl in flows for st in fl["steps"] for n in st["n"]}
    missing = sorted(ids - set(data["details"]))
    print(f"wrote {PAGE.name} ({PAGE.stat().st_size // 1024} KB, {len(flows)} diagrams, {len(icons)} icons)")
    if missing:
        print("no details for:", ", ".join(missing))


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TripMate: architecture and end-to-end flows</title>
<style>
  :root { --blue:#1f3a5f; --ink:#1d1d1f; --muted:#555555; --rule:#dde1e8; --soft:#fafbfd; --orange:#c75b00; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; color: var(--ink); background: #f4f6f9;
         font-size: 14px; line-height: 1.5; }
  header { background: var(--blue); color: #fff; padding: 14px 22px 12px; }
  header h1 { margin: 0; font-size: 19px; }
  header p { margin: 3px 0 0; color: #d3dce8; font-size: 12.5px; }
  nav { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 22px; background: #fff; border-bottom: 1px solid var(--rule);
        position: sticky; top: 0; z-index: 5; }
  nav button { font: inherit; font-size: 13px; border: 1px solid var(--rule); background: #fff; color: var(--blue);
               padding: 6px 13px; border-radius: 16px; cursor: pointer; }
  nav button:hover { border-color: var(--blue); }
  nav button.on { background: var(--blue); color: #fff; border-color: var(--blue); }
  main { display: grid; grid-template-columns: minmax(0, 1fr) 410px; gap: 14px; padding: 14px 22px 24px; align-items: start; }
  #wrap { background: #fff; border: 1px solid var(--rule); border-radius: 8px; position: relative; }
  #tools { display: flex; gap: 6px; align-items: center; padding: 8px 10px; border-bottom: 1px solid var(--rule); font-size: 12.5px; color: var(--muted); }
  #tools button { font: inherit; border: 1px solid var(--rule); background: #fff; color: var(--blue); padding: 2px 10px; border-radius: 4px; cursor: pointer; }
  #tools a { margin-left: auto; color: var(--blue); }
  #stage { overflow: auto; height: calc(100vh - 225px); min-height: 420px; padding: 6px; }
  #stage svg { display: block; height: auto; }
  aside { background: #fff; border: 1px solid var(--rule); border-radius: 8px; padding: 14px 16px 16px; position: sticky; top: 62px;
          max-height: calc(100vh - 78px); overflow: auto; }
  aside h2 { color: var(--blue); font-size: 16px; margin: 0 0 6px; }
  aside h3 { color: var(--blue); font-size: 13.5px; margin: 0 0 4px; }
  aside p { margin: 0 0 8px; }
  aside ul, aside ol { margin: 0 0 8px; padding-left: 18px; }
  aside li { margin: 0 0 4px; }
  code { font-family: Menlo, monospace; font-size: 12px; background: #f1f1f4; padding: 1px 4px; border-radius: 3px; }
  .intro { color: var(--muted); font-size: 13px; }
  p.intro.lead { color: var(--ink); }
  .card ul.what { margin: 0 0 8px; padding-left: 18px; }
  .card ul.what li { margin: 0 0 6px; }
  .card p.why { font-size: 13px; margin: 0 0 8px; }
  .card p.why b, .card .watch b { color: var(--blue); }
  .card .watch { margin: 0 0 8px; padding: 7px 11px 1px; font-size: 13px; }
  .card .watch b { color: var(--orange); }
  .controls { display: flex; gap: 6px; align-items: center; margin: 10px 0 8px; }
  .controls button { font: inherit; font-size: 13px; border: 1px solid var(--blue); background: #fff; color: var(--blue);
                     padding: 4px 11px; border-radius: 4px; cursor: pointer; }
  .controls button.primary { background: var(--blue); color: #fff; }
  .controls button:disabled { opacity: .35; cursor: default; }
  .controls .count { margin-left: auto; color: var(--muted); font-size: 12.5px; }
  .card { background: var(--soft); border-left: 4px solid var(--blue); padding: 10px 12px 4px; margin: 0 0 10px; }
  ol.steps { padding-left: 22px; }
  ol.steps li { cursor: pointer; color: var(--muted); font-size: 13px; }
  ol.steps li.on { color: var(--ink); font-weight: bold; }
  ol.steps li:hover { color: var(--blue); }
  .kv { font-size: 13px; margin: 0 0 4px; }
  .kv b { color: var(--blue); }
  .watch { background: #fff4e8; border-left: 4px solid var(--orange); padding: 8px 12px 2px; margin: 8px 0; }
  .watch li { font-size: 13px; }
  #nodebox { border-top: 1px solid var(--rule); margin-top: 12px; padding-top: 10px; }
  #nodebox:empty { display: none; }
  .legend { font-size: 12px; color: var(--muted); margin: 4px 0 8px; }
  .legend i { display: inline-block; width: 22px; height: 0; border-top: 3px solid; vertical-align: 3px; margin: 0 4px 0 10px; }
  .legend i:first-child { margin-left: 0; }
  #stage g.node { cursor: pointer; transition: opacity .2s; }
  #stage g.edge { transition: opacity .2s; }
  .dim { opacity: .15; }
  .faded { opacity: .45; }
  .flow-on path { stroke-dasharray: 10 6 !important; animation: dash 1s linear infinite; }
  @keyframes dash { to { stroke-dashoffset: -32; } }
  @media (prefers-reduced-motion: reduce) { .flow-on path { animation: none; } }
  @media (max-width: 1100px) { main { grid-template-columns: 1fr; } aside { position: static; max-height: none; } }
</style>
</head>
<body>
<header>
  <h1>TripMate: multi-agent travel planner on Amazon Bedrock · architecture and end-to-end flows</h1>
  <p>Diagrams as code (mingrammer <code style="background:#2e5486;color:#fff">diagrams</code>, cloud/architecture.py), drawn from the
     code after the production fixes · 31 Dec 2026 · the app, CI and the Terraform for both plans are built and tested; neither plan
     is deployed yet: Plan A on ECS Fargate (deploy/ecs), Plan B on Bedrock AgentCore (deploy/agentcore) · 1 Jan 2027: tab 8 adds
     Plan A's network with the proposed LLM gateway (design only, docs/design)</p>
</header>
<nav id="tabs"></nav>
<main>
  <div id="wrap">
    <div id="tools"><span>Zoom</span><button id="zout">−</button><button id="zfit">Fit</button><button id="zin">+</button>
      <span id="zlabel"></span><a id="png" target="_blank">Open the PNG</a></div>
    <div id="stage"></div>
  </div>
  <aside><div id="flowbox"></div><div id="nodebox"></div></aside>
</main>
<script type="application/json" id="data">/*__DATA__*/</script>
<script>
"use strict";
const DATA = JSON.parse(document.getElementById("data").textContent);
const XLINK = "http://www.w3.org/1999/xlink", NS = "http://www.w3.org/2000/svg";
let flow = null, stepIdx = 0, timer = null, selected = null, zoom = 1, idx = null;

function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
function rich(s) { return esc(s).replace(/\[\[(.+?)\]\]/g, "<code>$1</code>"); }

function mount() {
  const stage = document.getElementById("stage");
  stage.innerHTML = flow.svg;
  const svg = stage.querySelector("svg");
  svg.removeAttribute("width"); svg.removeAttribute("height");
  svg.querySelectorAll("image[data-icon]").forEach(im => {
    const uri = DATA.icons[im.dataset.icon];
    im.setAttribute("href", uri); im.setAttributeNS(XLINK, "xlink:href", uri);
  });
  const nodes = {}, edges = [];
  svg.querySelectorAll("g.node").forEach(g => {
    const id = g.querySelector("title").textContent.trim();
    nodes[id] = g;
    g.addEventListener("mouseenter", () => { if (!timer) focus(id); });
    g.addEventListener("mouseleave", () => { if (!timer) focus(selected); });
    g.addEventListener("click", ev => { ev.stopPropagation(); selected = id; focus(id); details(id); });
  });
  svg.querySelectorAll("g.edge").forEach(g => {
    const [a, b] = g.querySelector("title").textContent.split("->").map(s => s.trim());
    const path = g.querySelector("path");
    if (!path) return;
    edges.push({ a, b, g, path, w: path.getAttribute("stroke-width") || "1" });
  });
  svg.addEventListener("click", () => { selected = null; focus(null); details(null); });
  idx = { svg, nodes, edges };
  applyZoom();
  document.getElementById("png").href = "cloud/out/" + flow.file + ".png";
}

function ring(g, on) {
  const old = g.querySelector("rect.ring");
  if (old) old.remove();
  if (!on) return;
  const b = g.getBBox();
  const r = document.createElementNS(NS, "rect");
  r.setAttribute("class", "ring");
  r.setAttribute("x", b.x - 6); r.setAttribute("y", b.y - 6);
  r.setAttribute("width", b.width + 12); r.setAttribute("height", b.height + 12);
  r.setAttribute("rx", 10); r.setAttribute("fill", "#fff4e8"); r.setAttribute("stroke", "#c75b00"); r.setAttribute("stroke-width", 3);
  g.insertBefore(r, g.firstChild);
}

function clear() {
  for (const id in idx.nodes) { const g = idx.nodes[id]; g.classList.remove("dim", "faded"); ring(g, false); }
  idx.edges.forEach(e => { e.g.classList.remove("dim", "faded", "flow-on"); e.path.setAttribute("stroke-width", e.w); });
}

function focus(id) {
  clear();
  if (!id) { if (flow && !timer && stepIdx !== null) showStep(); return; }
  const adj = new Set([id]);
  idx.edges.forEach(e => {
    const on = e.a === id || e.b === id;
    if (on) { adj.add(e.a); adj.add(e.b); e.path.setAttribute("stroke-width", 3); } else e.g.classList.add("dim");
  });
  for (const n in idx.nodes) if (!adj.has(n)) idx.nodes[n].classList.add("dim");
  ring(idx.nodes[id], true);
}

function stepSet(st) {
  const s = new Set(st.n || []);
  st.e.forEach(([a, b]) => { s.add(a); s.add(b); });
  return s;
}

function showStep() {
  clear();
  const steps = flow.steps, st = steps[stepIdx];
  const key = (a, b) => a + "->" + b;
  const now = new Set(st.e.map(([a, b]) => key(a, b)));
  const past = new Set();
  for (let i = 0; i < stepIdx; i++) steps[i].e.forEach(([a, b]) => past.add(key(a, b)));
  idx.edges.forEach(e => {
    const k = key(e.a, e.b);
    if (now.has(k)) { e.g.classList.add("flow-on"); e.path.setAttribute("stroke-width", 3.4); }
    else if (past.has(k)) e.g.classList.add("faded");
    else e.g.classList.add("dim");
  });
  const active = stepSet(st), seen = new Set();
  for (let i = 0; i < stepIdx; i++) stepSet(steps[i]).forEach(x => seen.add(x));
  for (const n in idx.nodes) {
    const g = idx.nodes[n];
    if (active.has(n)) ring(g, true);
    else if (seen.has(n)) g.classList.add("faded");
    else g.classList.add("dim");
  }
  reveal(active);
}

function reveal(ids) {
  // Centre the step's boxes in the scrollable stage, so a tall diagram never hides the active step.
  const stage = document.getElementById("stage"), sr = stage.getBoundingClientRect();
  let top = Infinity, bottom = -Infinity, left = Infinity, right = -Infinity;
  ids.forEach(id => {
    const g = idx.nodes[id];
    if (!g) return;
    const r = g.getBoundingClientRect();
    top = Math.min(top, r.top); bottom = Math.max(bottom, r.bottom); left = Math.min(left, r.left); right = Math.max(right, r.right);
  });
  if (!isFinite(top)) return;
  stage.scrollTo({ top: Math.max(0, (top + bottom) / 2 - sr.top + stage.scrollTop - stage.clientHeight / 2),
                   left: Math.max(0, (left + right) / 2 - sr.left + stage.scrollLeft - stage.clientWidth / 2), behavior: "smooth" });
}

function details(id) {
  const box = document.getElementById("nodebox");
  if (!id) { box.innerHTML = ""; return; }
  const d = DATA.details[id];
  if (!d) { box.innerHTML = `<h2>${esc(id)}</h2>`; return; }
  let h = `<h2>${esc(d.t)}</h2>`;
  if (d.w) h += `<p>${rich(d.w)}</p>`;
  if (d.st) h += `<p class="kv"><b>Status:</b> ${rich(d.st)}</p>`;
  if (d.c) h += `<p class="kv"><b>Defined in:</b> <code>${esc(d.c)}</code></p>`;
  if (d.f && d.f.length) h += "<ul>" + d.f.map(x => `<li>${rich(x)}</li>`).join("") + "</ul>";
  if (d.x && d.x.length) h += '<div class="watch"><b>Watch</b><ul>' + d.x.map(x => `<li>${rich(x)}</li>`).join("") + "</ul></div>";
  box.innerHTML = h;
  box.scrollIntoView({ block: "nearest", behavior: "smooth" });  // the details sit below the step list
}

function card(st) {
  let h = `<div class="card"><h3>${stepIdx + 1}. ${esc(st.t)}</h3>`;
  h += '<ul class="what">' + st.what.map(x => `<li>${rich(x)}</li>`).join("") + "</ul>";
  if (st.why) h += `<p class="why"><b>Why:</b> ${rich(st.why)}</p>`;
  if (st.watch) h += `<div class="watch"><p><b>Watch:</b> ${rich(st.watch)}</p></div>`;
  return h + "</div>";
}

function panel() {
  const box = document.getElementById("flowbox"), st = flow.steps[stepIdx];
  box.innerHTML = `<h2>${esc(flow.title)}</h2><p class="intro lead">${rich(flow.intro)}</p>
    <div class="legend"><i style="color:darkgreen"></i>private path inside AWS, or allowed<i style="color:firebrick"></i>leaves AWS, blocked, or a risk
      <i style="color:#888;border-top-style:dashed"></i>secondary <i style="color:#888;border-top-style:dotted"></i>config, credentials</div>
    <div class="controls"><button id="prev">◀ Back</button><button id="next" class="primary">Next ▶</button>
      <button id="play">${timer ? "Pause" : "Play"}</button><span class="count">Step ${stepIdx + 1} of ${flow.steps.length}</span></div>
    ${card(st)}
    <ol class="steps">${flow.steps.map((s, i) => `<li data-i="${i}" class="${i === stepIdx ? "on" : ""}">${esc(s.t)}</li>`).join("")}</ol>
    <p class="intro">Hover a box for its connections; click it for what it is, whether it's built, and where it's defined.</p>`;
  document.getElementById("prev").disabled = stepIdx === 0;
  document.getElementById("next").disabled = stepIdx === flow.steps.length - 1;
  document.getElementById("prev").onclick = () => go(stepIdx - 1);
  document.getElementById("next").onclick = () => go(stepIdx + 1);
  document.getElementById("play").onclick = play;
  box.querySelectorAll("ol.steps li").forEach(li => li.onclick = () => go(+li.dataset.i));
}

function go(i) {
  stepIdx = Math.max(0, Math.min(flow.steps.length - 1, i));
  selected = null; details(null);
  showStep(); panel();
  document.querySelector("aside").scrollTop = 0;  // show the new step's text, not wherever the panel was scrolled
  history.replaceState(null, "", "#" + flow.key + "/" + (stepIdx + 1));
}

function dwell(st) {
  // Play waits long enough to read a step: about 280 ms a word, between 6 and 30 seconds.
  const words = [st.t, ...st.what, st.why, st.watch].join(" ").split(/\s+/).length;
  return Math.min(30000, Math.max(6000, words * 280));
}

function stopPlay() { if (timer) { clearTimeout(timer); timer = null; } }

function play() {
  if (timer) { stopPlay(); panel(); return; }
  if (stepIdx >= flow.steps.length - 1) stepIdx = -1;
  const tick = () => {
    if (stepIdx >= flow.steps.length - 1) { timer = null; panel(); return; }
    timer = setTimeout(tick, dwell(flow.steps[stepIdx + 1]));
    go(stepIdx + 1);
  };
  tick();
}

function applyZoom() {
  // 100% = fit the stage width, but never larger than the diagram's own size, so a tall,
  // narrow diagram isn't blown up and a wide one still fits.
  if (!idx) return;
  const vb = idx.svg.viewBox && idx.svg.viewBox.baseVal;
  const stageW = document.getElementById("stage").clientWidth - 12;
  const natural = vb && vb.width ? vb.width : stageW;
  idx.svg.style.width = (Math.min(stageW, natural) * zoom) + "px";
  document.getElementById("zlabel").textContent = Math.round(zoom * 100) + "%";
}

function open(key, step) {
  stopPlay();
  flow = DATA.flows.find(f => f.key === key) || DATA.flows[0];
  document.querySelectorAll("nav button").forEach(b => b.classList.toggle("on", b.dataset.key === flow.key));
  zoom = 1; selected = null;
  mount(); details(null); go(step || 0);
}

function init() {
  const nav = document.getElementById("tabs");
  const TAB = { full: "Plan A (ECS Fargate) · one page", agentcore: "Plan B (Bedrock AgentCore) · one page",
                workflow: "Agent workflow", e2e: "One request, end to end",
                guardrail: "Guardrail layers", identity: "Identity and secrets", quality: "Tests, evals, delivery",
                network: "Plan A (ECS Fargate) · network + LLM gateway (proposed)" };
  DATA.flows.forEach((f, i) => {
    const b = document.createElement("button");
    b.textContent = (i + 1) + " · " + (TAB[f.key] || f.title);
    b.dataset.key = f.key; b.onclick = () => open(f.key, 0);
    nav.appendChild(b);
  });
  document.getElementById("zin").onclick = () => { zoom = Math.min(4, zoom * 1.5); applyZoom(); };
  document.getElementById("zout").onclick = () => { zoom = Math.max(0.5, zoom / 1.5); applyZoom(); };
  document.getElementById("zfit").onclick = () => { zoom = 1; applyZoom(); };
  window.addEventListener("resize", applyZoom);
  document.addEventListener("keydown", ev => {
    if (ev.key === "ArrowRight") go(stepIdx + 1);
    if (ev.key === "ArrowLeft") go(stepIdx - 1);
    if (ev.key === "Escape") { selected = null; focus(null); details(null); }
    if (ev.key === "+" || ev.key === "=") { zoom = Math.min(4, zoom * 1.5); applyZoom(); }
    if (ev.key === "-") { zoom = Math.max(0.5, zoom / 1.5); applyZoom(); }
  });
  const [key, step] = decodeURIComponent(location.hash.slice(1)).split("/");
  open(key || DATA.flows[0].key, step ? +step - 1 : 0);
}
init();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    if "--render" in sys.argv:
        subprocess.run([sys.executable, str(HERE / "architecture.py")], check=True)
    build()
