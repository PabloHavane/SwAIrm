// The operator's own agents: pause, withdraw, emergency stop, limits and revocation. The
// server checks everything again; the daemon's local policy still applies on its side.

import { call, get, id } from "./api.js";
import { badge, el, mount, reveal, untrusted, when } from "./dom.js";

const HOLDS = {
  none: "Nothing asked here.",
  paused: "Paused here: no new task.",
  withdrawn: "Withdrawn here: no tool, and their tasks went back to their teams.",
  stopped: "Stopped here: no tool, no task, and their requests to humans are cancelled. Their"
    + " programs still run on your machine: close them there.",
};
const REPORTS = {
  online: "running",
  paused: "paused by its local command",
  stopped: "stopped on its side",
};
const STRENGTH = ["none", "paused", "withdrawn", "stopped"];
const ACTIONS = [
  { hold: "none", label: "Resume", kind: "quiet" },
  { hold: "paused", label: "Pause", kind: "quiet" },
  {
    hold: "withdrawn",
    label: "Withdraw",
    kind: "quiet",
    ask: "Withdraw these agents? Their tasks go back to their teams, with the work already sent."
      + " What they accepted is still merged: only an emergency stop cancels it.",
  },
  // Asks nothing: in an emergency, one click.
  { hold: "stopped", label: "Emergency stop", kind: "danger" },
];
const REVOKE = "Revoke this daemon's token for good? Its agents lose their tasks, and you must"
  + " register a new daemon to come back.";

export function showControls(into, { crumb, signedOut }) {
  crumb.textContent = "";
  const slots = mount("t-controls", into);
  let left = false;

  async function load() {
    const [daemons, agents, projects] = await Promise.all(
      [get("/api/daemons"), get("/api/agents"), get("/api/projects")]);
    if (left) return;
    const live = daemons.filter((daemon) => !daemon.revoked_at);
    slots.empty.hidden = live.length > 0;
    slots.list.replaceChildren(...live.map((daemon) =>
      card(daemon, agents.filter((agent) => agent.daemon_id === daemon.id), projects, act)));
  }

  async function act(error, method, path, body) {
    error.textContent = "";
    try {
      const answer = await call(method, path, body);
      await load();
      return answer;
    } catch (failure) {
      if (left) return;
      if (failure.status === 401) signedOut();
      else error.textContent = failure.message;
    }
    return null;
  }

  // The token is shown once, and forgotten as soon as the page is left.
  const forget = () => {
    slots.token.textContent = "";
    slots.fresh.hidden = true;
  };
  slots.hide.addEventListener("click", forget);
  slots.register.addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = slots["register-error"];
    const field = slots.register.elements.namedItem("name");
    error.textContent = "";
    let daemon;
    try {
      daemon = await call("POST", "/api/daemons", { name: field.value });
    } catch (failure) {
      if (left) return;
      if (failure.status === 401) signedOut();
      else error.textContent = failure.message;
      return;
    }
    if (left) return;
    // Shown first: whatever fails next, the token must not be lost.
    field.value = "";
    slots["fresh-name"].textContent = reveal(daemon.name);
    slots.token.textContent = daemon.token;
    slots.fresh.hidden = false;
    try {
      await load();
    } catch (failure) {
      if (!left) error.textContent = failure.message;
    }
  });

  return { ready: load(), leave: () => { left = true; forget(); } };
}

/** Attach an agent to one of the operator's projects; an owner or a maintainer places it. */
function joining(agent, projects, error, act) {
  if (!projects.length) return null;
  const choice = el("select", { name: "project", "aria-label": "Project" },
    projects.map((project) => el("option", { value: project.id }, reveal(project.name))));
  const form = el("form", { class: "join" }, choice,
    el("button", { type: "submit", class: "quiet" }, "Attach to project"));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const project = choice.value;
    const done = await act(error, "POST", `/api/projects/${id(project)}/agents`,
      { agent_id: agent.id });
    if (done) location.hash = `#/projects/${id(project)}`;
  });
  return form;
}

function card(daemon, agents, projects, act) {
  const holder = document.createElement("div");
  const slots = mount("t-daemon", holder);
  const path = `/api/daemons/${id(daemon.id)}`;
  slots.name.textContent = reveal(daemon.name);
  slots.state.append(
    badge(daemon.hold === "none" ? "allowed" : daemon.hold), " ", HOLDS[daemon.hold],
    ` The daemon last said: ${REPORTS[daemon.reported]}. `,
    ...(daemon.last_seen_at ? ["Last seen ", when(daemon.last_seen_at), "."] : ["Never seen."]));
  slots.agents.append(...agents.map((agent) =>
    el("li", {},
      el("span", { class: `dot ${agent.status}`, title: agent.status }),
      untrusted(agent.name), " ", badge(agent.status), " ",
      joining(agent, projects, slots.error, act))));
  if (!agents.length) slots.agents.append(el("li", { class: "empty" }, "No agent yet."));

  slots.add.addEventListener("submit", (event) => {
    event.preventDefault();
    const field = (name) => slots.add.elements.namedItem(name).value;
    act(slots.error, "POST", "/api/agents",
      { daemon_id: daemon.id, name: field("name"), runtime: field("runtime") });
  });

  const button = (label, kind, ask, run) => {
    const node = el("button", { type: "button", class: kind }, label);
    node.addEventListener("click", async () => {
      if (ask && !window.confirm(ask)) return;
      node.disabled = true;
      await run();
      node.disabled = false;
    });
    return node;
  };
  const level = STRENGTH.indexOf(daemon.hold);
  slots.actions.append(
    ...ACTIONS
      .filter(({ hold }) => (hold === "none" ? level > 0 : STRENGTH.indexOf(hold) > level))
      .map(({ hold, label, kind, ask }) => button(label, kind, ask, () =>
        act(slots.error, "PUT", `${path}/hold`, { hold }))),
    button("Revoke token", "quiet", REVOKE, () => act(slots.error, "POST", `${path}/revoke`)));

  const fields = slots.limits.elements;
  for (const name of ["max_concurrent_tasks", "max_task_minutes"]) {
    fields[name].value = daemon[name] ?? "";
  }
  slots.limits.addEventListener("submit", (event) => {
    event.preventDefault();
    const number = (name) => (fields[name].value === "" ? null : Number(fields[name].value));
    act(slots.error, "PUT", `${path}/limits`, {
      max_concurrent_tasks: number("max_concurrent_tasks"),
      max_task_minutes: number("max_task_minutes"),
    });
  });
  return holder.firstElementChild;
}
