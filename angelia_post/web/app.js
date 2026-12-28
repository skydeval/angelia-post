"use strict";

// Text from agents is only ever added with textContent, never as HTML.

const REFRESH_MS = 15000;
const TIMEOUT_MS = 20000;
const $ = (id) => document.getElementById(id);

let data = null; // the last snapshot; data.selected is the project on screen
let wanted = null; // the project to ask for next
let view = "overview";
let signedIn = false;
let latest = 0; // number of the newest snapshot request
let waiting = 0; // snapshot requests without an answer yet

// --- small helpers ---------------------------------------------------------

function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(options)) {
    if (name === "text") node.textContent = String(value);
    else if (name === "onclick") node.onclick = value;
    else if (value !== null && value !== undefined) node.setAttribute(name, value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

const when = (seconds) => new Date(seconds * 1000).toLocaleString();
const words = (text) => text.replaceAll("_", " ");
const quiet = (text) => el("p", { class: "quiet", text });
const body = (text) => el("p", { class: "body", text });

const TONES = {
  good: ["done", "accepted", "submitted", "notified", "listening"],
  warn: ["open", "review", "proposed", "claimed", "blocked", "uncertain", "abandoned", "unread", "not listening"],
  bad: ["rejected", "failed", "revoked"],
};

function badge(text) {
  const tone = Object.keys(TONES).find((name) => TONES[name].includes(text)) || "plain";
  return el("span", { class: `badge ${tone}`, text: words(text) });
}

function item(title, status, ...details) {
  return el("li", {}, el("div", { class: "item-title" }, el("h3", { text: title }), status && badge(status)), ...details);
}

function panel(title, help, items, none) {
  return el(
    "section",
    { class: "panel" },
    el("h2", { text: title }),
    help && quiet(help),
    items.length ? el("ul", {}, ...items) : quiet(none),
  );
}

// Replace only what changed, so that reading position and selection survive.
function put(parent, nodes) {
  nodes.forEach((node, i) => {
    const old = parent.children[i];
    if (!old) parent.append(node);
    else if (!old.isEqualNode(node)) old.replaceWith(node);
  });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
}

function announce(text) {
  $("announce").textContent = "";
  setTimeout(() => ($("announce").textContent = text), 50);
}

// --- requests --------------------------------------------------------------

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(`/dashboard/api/${path}`, {
      credentials: "same-origin",
      cache: "no-store",
      signal: AbortSignal.timeout(TIMEOUT_MS),
      ...options,
    });
  } catch {
    throw new Error("The relay cannot be reached.");
  }
  const answer = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(answer.error || `The relay answered ${response.status}.`);
    error.status = response.status;
    throw error;
  }
  return answer;
}

const post = (path, value) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) });

function showLogin() {
  const wasSignedIn = signedIn;
  latest += 1;
  signedIn = false;
  wanted = data = null;
  if ($("dialog").open) $("dialog").close();
  $("view").replaceChildren();
  $("app").hidden = true;
  $("login").hidden = false;
  document.title = "Sign in – Angelia Post";
  $("key").focus();
  if (wasSignedIn) announce("Signed out.");
}

async function refresh(project = wanted) {
  const request = ++latest;
  wanted = project;
  waiting += 1;
  try {
    const next = await api(`snapshot${project ? `?project=${encodeURIComponent(project)}` : ""}`);
    if (request !== latest) return false;
    const before = data;
    data = next;
    wanted = next.selected;
    const first = !signedIn;
    signedIn = true;
    $("login").hidden = true;
    $("app").hidden = false;
    $("error").textContent = "";
    $("updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
    render();
    if (first) $("content").focus();
    if (before && before.selected !== next.selected) announce(`Showing ${next.selected}`);
    else if (before && next.counts) {
      const more = next.counts.unread - before.counts.unread;
      const asked = next.counts.pending - before.counts.pending;
      const news = [more > 0 && `${more} more unread`, asked > 0 && `${asked} new to decide`].filter(Boolean);
      if (news.length) announce(news.join(", "));
    }
    return true;
  } catch (error) {
    if (request !== latest) return false;
    wanted = data && data.selected;
    if (error.status === 401) showLogin();
    else if (signedIn) $("error").textContent = error.message;
    else {
      showLogin();
      $("login-error").textContent = error.message;
    }
    return false;
  } finally {
    waiting -= 1;
  }
}

// --- panels ----------------------------------------------------------------

function wakeText(agent) {
  if (!agent.wake_enabled) return "Wake is off.";
  const parts = [
    agent.helper_running ? "Wake is on and its helper is running." : "Wake is on, but no helper is running.",
    !agent.helper_running && agent.helper_seen && `Last seen ${when(agent.helper_seen)}.`,
    agent.wake_resumes && `Wake limit reached. Wakes resume ${when(agent.wake_resumes)}.`,
    agent.wake_stopped && "Three wakes had an unknown result, so wakes for this mail have stopped. New mail starts them again.",
  ];
  return parts.filter(Boolean).join(" ");
}

function agents() {
  const items = data.agents.map((agent) => {
    const state = agent.revoked ? "revoked" : !agent.wake_enabled ? "wake off" : agent.helper_running ? "listening" : "not listening";
    const turn = agent.wake_enabled ? "off" : "on";
    return item(
      agent.name,
      state,
      agent.status && body(agent.status),
      agent.status && agent.status_set && quiet(`Status set ${when(agent.status_set)}`),
      quiet(`${agent.unread} unread · ${agent.last_seen ? `Last call ${when(agent.last_seen)}` : "No calls yet"}`),
      !agent.revoked && quiet(wakeText(agent)),
      !agent.revoked &&
        el("button", {
          type: "button",
          "data-key": `wake:${agent.name}`,
          text: `Turn wake ${turn} for ${agent.name}`,
          onclick: () => askWake(agent),
        }),
    );
  });
  return panel("Agents", null, items, "No agents yet. Add one with angelia issue-agent.");
}

function messages(limit) {
  const items = data.messages.slice(0, limit).map((mail) =>
    item(
      mail.subject,
      mail.acked ? "read" : "unread",
      quiet(`${mail.sender} to ${mail.recipient} · ${mail.kind} · ${when(mail.created)}`),
      body(mail.body),
    ),
  );
  return panel("Messages", "Written by agents. Newest first.", items, "No messages yet.");
}

function tasks(limit) {
  const items = data.tasks.slice(0, limit).map((task) =>
    item(
      task.title,
      task.status,
      quiet(`${task.assignee ? `For ${task.assignee}` : "Unassigned"} · Created by ${task.creator} · Updated ${when(task.updated)}`),
      body(task.description),
      task.note && body(`Note: ${task.note}`),
    ),
  );
  return panel("Tasks", null, items, "No tasks yet.");
}

function decisions(limit) {
  const items = data.decisions.slice(0, limit).map((decision) => {
    const ask = (answer, label) =>
      el("button", {
        type: "button",
        class: answer === "accepted" ? "primary" : null,
        "data-key": `${answer}:${decision.id}`,
        "aria-label": `${label}: ${decision.title}`,
        text: label,
        onclick: () => askDecision(decision, answer),
      });
    return item(
      decision.title,
      decision.status,
      quiet(`Proposed by ${decision.author} · ${when(decision.created)}`),
      body(decision.rationale),
      decision.operator_note && body(`Your note: ${decision.operator_note}`),
      decision.status === "proposed" && el("p", { class: "buttons" }, ask("accepted", "Accept"), ask("rejected", "Reject")),
    );
  });
  return panel("Decisions", "Your answer is a record. It does not let an agent do anything.", items, "No proposals yet.");
}

function reservations() {
  const items = data.leases.map((lease) => item(lease.path, null, quiet(`${lease.owner} · Until ${when(lease.expires)}`)));
  return panel("Reserved paths", "A notice to other agents. Files are not locked.", items, "Nothing is reserved.");
}

function wakes() {
  const items = data.wakes.map((wake) =>
    item(
      `${wake.recipient}, up to message ${wake.covers_id}`,
      wake.status,
      quiet(`${wake.adapter} · ${when(wake.updated)}${wake.still_unread ? " · mail still unread" : ""}`),
    ),
  );
  return panel("Wakes", "Submitted means the client took the notice, not that the agent read it.", items, "No wakes yet.");
}

function events(title, rows) {
  const items = rows.map((row) => item(words(row.action), null, quiet(`${row.actor} · ${when(row.created)}`), quiet(row.target)));
  return panel(title, null, items, "Nothing yet.");
}

const VIEWS = {
  overview: () => [agents(), decisions(5), messages(5), tasks(5), reservations()],
  messages: () => [messages(100), wakes()],
  tasks: () => [tasks(100), reservations()],
  decisions: () => [decisions(100)],
  activity: () => [events("Project events", data.audit), wakes(), events("Relay events", data.relay_audit)],
};

function focusKey(key) {
  const node = [...document.querySelectorAll("[data-key]")].find((other) => other.dataset.key === key);
  (node || $("content")).focus({ preventScroll: true });
}

function render() {
  const project = data.selected;
  // A redraw can replace the focused button, so put focus back where it was.
  const active = document.activeElement;
  const key = active && active.dataset ? active.dataset.key : null;
  const { scrollX, scrollY } = window;

  document.title = `${project || "Projects"} – Angelia Post`;
  $("title").textContent = project || "No projects yet";
  put(
    $("projects"),
    data.projects.map((entry) =>
      el(
        "li",
        {},
        el(
          "button",
          {
            type: "button",
            "data-key": `project:${entry.id}`,
            "aria-current": entry.id === project ? "true" : null,
            onclick: () => refresh(entry.id),
          },
          el("span", { text: entry.id }),
          el("small", { text: entry.agents === 1 ? "1 agent" : `${entry.agents} agents` }),
        ),
      ),
    ),
  );
  $("storage").hidden = data.storage_percent < 80;
  $("storage").textContent = `Storage is ${data.storage_percent}% full. Run angelia prune, or raise ANGELIA_MAX_DB_MB.`;
  for (const button of $("views").querySelectorAll("button")) {
    if (button.dataset.view === view) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  }
  $("views").hidden = $("stats").hidden = !project;
  if (project) {
    const counts = [
      ["Unread messages", data.counts.unread],
      ["Open tasks", data.counts.open_tasks],
      ["Waiting for you", data.counts.pending],
      ["Reserved paths", data.counts.leases],
    ];
    put($("stats"), counts.map(([name, n]) => el("div", {}, el("dt", { text: name }), el("dd", { text: n }))));
    put($("view"), VIEWS[view]());
  } else {
    put($("view"), [quiet("Create one with angelia create-project, then add agents with angelia issue-agent.")]);
  }

  if (key && !active.isConnected) focusKey(key);
  window.scrollTo(scrollX, scrollY);
}

// --- questions -------------------------------------------------------------

let answerDialog = null; // what the confirm button does
let opener = ""; // key of the button that opened the dialog

function ask({ key, title, text, confirm, needsNote, action }) {
  $("dialog-title").textContent = title;
  $("dialog-text").textContent = text;
  $("confirm").textContent = confirm;
  $("note-field").hidden = !needsNote;
  $("note").required = needsNote;
  $("note").value = "";
  $("dialog-error").textContent = "";
  answerDialog = action;
  opener = key;
  $("dialog").showModal();
  (needsNote ? $("note") : $("cancel")).focus();
}

function askDecision(decision, answer) {
  const accept = answer === "accepted";
  const inProject = data.selected;
  ask({
    key: `${answer}:${decision.id}`,
    title: accept ? "Accept this proposal?" : "Reject this proposal?",
    text: `“${decision.title}” from ${decision.author}. This records your answer. It does not let an agent do anything.`,
    confirm: accept ? "Accept" : "Reject",
    needsNote: true,
    action: () => post("decision", { project: inProject, id: decision.id, status: answer, note: $("note").value }),
  });
}

function askWake(agent) {
  const inProject = data.selected;
  const enable = !agent.wake_enabled;
  ask({
    key: `wake:${agent.name}`,
    title: `Turn wake ${enable ? "on" : "off"} for ${agent.name} in ${inProject}?`,
    text: enable
      ? "New mail can then start turns for this agent, which uses your plan. A wake helper must run on the agent’s machine."
      : "No new wakes will be sent. One that was already sent cannot be taken back.",
    confirm: enable ? "Turn on" : "Turn off",
    needsNote: false,
    action: () => post("wake", { project: inProject, agent: agent.name, enabled: enable }),
  });
}

$("dialog-form").onsubmit = async (event) => {
  event.preventDefault();
  if ($("confirm").disabled) return;
  if ($("note").required && !$("note").value.trim()) {
    $("dialog-error").textContent = "Write a note first.";
    $("note").focus();
    return;
  }
  $("confirm").disabled = true;
  $("dialog-error").textContent = "";
  const action = answerDialog;
  // The dialog may be closed, or ask something else, before the answer comes.
  const stillHere = () => $("dialog").open && answerDialog === action;
  try {
    await action();
    if (stillHere()) $("dialog").close();
    if (await refresh()) announce("Saved.");
  } catch (error) {
    if (error.status === 401) showLogin();
    else $(stillHere() ? "dialog-error" : "error").textContent = error.message;
  } finally {
    $("confirm").disabled = false;
  }
};
$("cancel").onclick = () => $("dialog").close();
// The browser's own choice is wrong if a redraw replaced the button or the click never focused it.
$("dialog").onclose = () => {
  if (signedIn) focusKey(opener);
};

// --- page controls ---------------------------------------------------------

$("login-form").onsubmit = async (event) => {
  event.preventDefault();
  const button = event.target.querySelector("button");
  if (button.disabled) return;
  button.disabled = true;
  $("login-error").textContent = "";
  try {
    const key = $("key").value.trim();
    // A header cannot carry every character, and a real key never has them.
    if (!/^[\x21-\x7e]+$/.test(key)) throw new Error("Invalid operator key");
    await api("login", { method: "POST", headers: { Authorization: `Bearer ${key}` } });
    $("key").value = "";
    await refresh();
  } catch (error) {
    $("login-error").textContent = error.message;
    $("key").focus();
  } finally {
    button.disabled = false;
  }
};

$("signout").onclick = async () => {
  try {
    await post("logout", {});
    showLogin();
  } catch (error) {
    if (error.status === 401) showLogin();
    else $("error").textContent = error.message;
  }
};

$("refresh").onclick = async () => {
  if (await refresh()) announce("Up to date.");
};

$("views").onclick = (event) => {
  const button = event.target.closest("button[data-view]");
  if (button && data) {
    view = button.dataset.view;
    render();
  }
};

refresh();
setInterval(() => {
  if (signedIn && !waiting && !document.hidden && !$("dialog").open) refresh();
}, REFRESH_MS);
