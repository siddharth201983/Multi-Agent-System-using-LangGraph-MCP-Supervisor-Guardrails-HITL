"use strict";

/*
 * TripMate UI. A plan runs in the background on the server:
 *   POST /v1/runs -> 202 {run_id}; then poll GET /v1/runs/{id} every 2 s,
 *   showing progress after every agent, until the draft is ready for review.
 *
 * XSS defence: the plan is model output, and model output is untrusted (a
 * poisoned web page can steer it). Markdown is turned into HTML by marked and
 * then CLEANED by DOMPurify before it touches the page. Everything else is set
 * with textContent. The server's Content-Security-Policy is the second layer.
 */

const LABELS = {
  supervisor: "🛡️ Safety check and plan",
  guardrail_blocked: "⛔ Blocked by the safety check",
  flight_agent: "✈️ Flights",
  hotel_agent: "🏨 Hotels",
  weather_agent: "🌦️ Weather",
  gather: "🧺 Results gathered",
  budget_agent: "💰 Budget",
  itinerary_agent: "🗓️ Draft itinerary",
  critic: "🔎 Self-review",
  human_approval: "👤 Your review",
  final_agent: "✅ Final plan",
};
const AGENT_CHIPS = {
  flight_agent: "✈️ Flight Agent",
  hotel_agent: "🏨 Hotel Agent",
  weather_agent: "🌦️ Weather Agent",
  budget_agent: "💰 Budget Agent",
  itinerary_agent: "🗓️ Itinerary Agent",
};
const POLL_MS = 2000;
const MAX_WAIT_MS = 15 * 60 * 1000;
const RUN_KEY = "tripmate.run";

let latestMarkdown = "";
let pollToken = 0;

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(await TripMateAuth.authHeaders()) };
  const response = await fetch(TripMateAuth.apiBase() + path, { ...options, headers, cache: "no-store" });
  if (response.status === 401) {
    TripMateAuth.onUnauthorized();
    throw new Error("Please sign in again.");
  }
  let data = {};
  try {
    data = await response.json();
  } catch (_) {
    data = {};
  }
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
  return data;
}

function renderMarkdown(element, markdown) {
  if (typeof DOMPurify === "undefined" || typeof marked === "undefined") {
    element.textContent = markdown || ""; // never fall back to raw innerHTML
    return;
  }
  const html = marked.parse(markdown || "", { gfm: true });
  element.innerHTML = DOMPurify.sanitize(html, {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["img", "style", "form", "input", "button", "textarea", "select", "iframe", "svg", "math"],
    FORBID_ATTR: ["style"],
  });
  element.querySelectorAll("a").forEach((a) => {
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer nofollow");
  });
}

function safeHref(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : null;
  } catch (_) {
    return null;
  }
}

function setBusy(busy) {
  ["sendBtn", "approveBtn", "reviseBtn"].forEach((id) => { $(id).disabled = busy; });
  $("btnText").classList.toggle("hidden", busy);
  $("btnLoader").classList.toggle("hidden", !busy);
  $("statusText").textContent = busy ? "Working…" : "Online";
}

function showError(message) {
  const box = $("errorBox");
  box.textContent = message;
  box.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "center" });
}

function hideError() {
  $("errorBox").classList.add("hidden");
  $("errorBox").textContent = "";
}

function renderProgress(run) {
  const result = run.result || {};
  $("workflowSection").classList.remove("hidden");
  $("supervisorReasoning").textContent = result.supervisor_reasoning || "The supervisor is planning…";

  const chips = $("agentChips");
  chips.replaceChildren();
  (result.selected_agents || []).forEach((agent) => {
    const chip = document.createElement("span");
    chip.className = "agent-chip";
    chip.textContent = AGENT_CHIPS[agent] || agent;
    chips.appendChild(chip);
  });

  const badge = $("guardrailBadge");
  if (run.status === "blocked") {
    badge.textContent = "Guardrail blocked";
    badge.classList.add("blocked");
  } else if (run.progress.includes("supervisor")) {
    badge.textContent = "Guardrail passed";
    badge.classList.remove("blocked");
  } else {
    badge.textContent = "Checking…";
    badge.classList.remove("blocked");
  }

  const list = $("progressList");
  list.replaceChildren();
  const seen = new Set();
  run.progress.forEach((node) => {
    const key = node === "itinerary_agent" && seen.has(node) ? "itinerary_revision" : node;
    seen.add(node);
    const item = document.createElement("li");
    item.className = "progress-item done";
    item.textContent = key === "itinerary_revision" ? "🗓️ Draft revised after self-review" : LABELS[node] || node;
    list.appendChild(item);
  });
  if (run.status === "queued" || run.status === "running") {
    const item = document.createElement("li");
    item.className = "progress-item pending";
    item.textContent = "Working…";
    list.appendChild(item);
  }
}

function renderNotices(result) {
  const notices = $("notices");
  notices.replaceChildren();
  const add = (text) => {
    const p = document.createElement("p");
    p.className = "notice";
    p.textContent = text;
    notices.appendChild(p);
  };
  if (result.model_fallback_used) add("The main model was busy, so the backup model wrote this. It may be less detailed.");
  if ((result.tool_errors || []).length) add(`Some live data was unavailable (${result.tool_errors.join(", ")}), so parts are general guidance.`);
  if (result.output_guardrail_intervened) add("Part of the answer was withheld by the output safety check.");
  if (result.critic_rounds) add("TripMate revised the draft once after checking it against your constraints.");
}

function renderDraftSources(result) {
  const box = $("draftSources");
  const list = $("draftSourcesList");
  list.replaceChildren();
  const sources = result.requires_approval ? result.sources || [] : [];
  sources.forEach((source) => {
    const href = safeHref(source.url);
    if (!href) return;
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = href;
    link.textContent = source.title || href;
    link.target = "_blank";
    link.rel = "noopener noreferrer nofollow";
    item.appendChild(link);
    list.appendChild(item);
  });
  box.classList.toggle("hidden", list.children.length === 0);
}

function showResult(run) {
  const result = run.result || {};
  latestMarkdown = result.answer || "";
  renderMarkdown($("resultBox"), latestMarkdown);
  renderNotices(result);
  renderDraftSources(result);
  $("runInfo").textContent = `Run: ${run.run_id}`;
  $("resultTitle").textContent = result.requires_approval ? "Draft Travel Plan" : "Your Final AI Travel Plan";
  $("resultSection").classList.remove("hidden");
  $("approvalSection").classList.toggle("hidden", run.status !== "awaiting_approval");
  if (run.status === "awaiting_approval") $("approvalRequest").textContent = result.approval_request || "";
  $("resultSection").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function poll(runId) {
  const token = ++pollToken;
  const started = Date.now();
  setBusy(true);
  try {
    while (token === pollToken) {
      const run = await api(`/v1/runs/${encodeURIComponent(runId)}`);
      renderProgress(run);
      if (run.status === "awaiting_approval" || run.status === "completed" || run.status === "blocked") {
        showResult(run);
        if (run.status !== "awaiting_approval") sessionStorage.removeItem(RUN_KEY);
        return;
      }
      if (run.status === "failed") {
        sessionStorage.removeItem(RUN_KEY);
        throw new Error(run.error || "The plan failed. Please try again.");
      }
      if (Date.now() - started > MAX_WAIT_MS) throw new Error("This is taking too long. Please try again later.");
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    }
  } catch (error) {
    showError(error.message);
  } finally {
    if (token === pollToken) setBusy(false);
  }
}

async function startRun() {
  hideError();
  const message = $("userInput").value.trim();
  if (!message) {
    showError("Please enter your travel request first.");
    return;
  }
  setBusy(true);
  try {
    $("resultSection").classList.add("hidden");
    $("approvalSection").classList.add("hidden");
    const run = await api("/v1/runs", { method: "POST", body: JSON.stringify({ message }) });
    sessionStorage.setItem(RUN_KEY, run.run_id);
    await poll(run.run_id);
  } catch (error) {
    showError(error.message);
    setBusy(false);
  }
}

async function submitApproval(approved) {
  hideError();
  const runId = sessionStorage.getItem(RUN_KEY);
  const feedback = $("approvalFeedback").value.trim();
  if (!runId) {
    showError("There is no draft waiting for approval.");
    return;
  }
  if (!approved && !feedback) {
    showError("Please enter revision feedback before requesting changes.");
    $("approvalFeedback").focus();
    return;
  }
  setBusy(true);
  try {
    await api(`/v1/runs/${encodeURIComponent(runId)}/approval`, {
      method: "POST",
      body: JSON.stringify({ approved, feedback }),
    });
    $("approvalSection").classList.add("hidden");
    $("approvalFeedback").value = "";
    await poll(runId);
  } catch (error) {
    showError(error.message);
    setBusy(false);
  }
}

function newPlan() {
  pollToken += 1;
  sessionStorage.removeItem(RUN_KEY);
  latestMarkdown = "";
  ["resultSection", "approvalSection", "workflowSection"].forEach((id) => $(id).classList.add("hidden"));
  hideError();
  setBusy(false);
  $("userInput").focus();
}

function copyResult() {
  const text = $("resultBox").innerText;
  if (!text) return;
  navigator.clipboard.writeText(text)
    .then(() => {
      const button = $("copyBtn");
      button.textContent = "Copied!";
      setTimeout(() => { button.textContent = "Copy"; }, 1400);
    })
    .catch(() => showError("Could not copy the plan."));
}

document.addEventListener("DOMContentLoaded", async () => {
  $("sendBtn").addEventListener("click", startRun);
  $("approveBtn").addEventListener("click", () => submitApproval(true));
  $("reviseBtn").addEventListener("click", () => submitApproval(false));
  $("copyBtn").addEventListener("click", copyResult);
  $("printBtn").addEventListener("click", () => window.print());
  $("newPlanBtn").addEventListener("click", newPlan);
  $("signOutBtn").addEventListener("click", () => TripMateAuth.signOut());
  document.querySelectorAll("[data-prompt]").forEach((button) => {
    button.addEventListener("click", () => { $("userInput").value = button.dataset.prompt; });
  });
  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key === "Enter") startRun();
  });

  try {
    const session = await TripMateAuth.init();
    $("userLabel").textContent = session.user ? `Signed in as ${session.user}` : "";
    $("signOutBtn").classList.toggle("hidden", session.mode !== "cognito");
    const pending = sessionStorage.getItem(RUN_KEY);
    if (pending) await poll(pending); // a refresh doesn't lose the run
  } catch (error) {
    showError(error.message);
  }
});
