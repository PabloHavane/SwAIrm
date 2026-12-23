// One project, live: the server sends the whole view each time it changes.

import { get, id } from "./api.js";
import { badge, el, mount, reveal, untrusted, when, words } from "./dom.js";
import { watch } from "./live.js";

const COLUMNS = [
  ["To do", ["created", "ready"]],
  ["Working", ["assigned", "in_progress"]],
  ["In review", ["in_review", "awaiting_approval", "merging"]],
  ["Failed", ["failed"]],
  ["Closed", ["done", "cancelled"]],
];

/** Show a project in `into` until the returned function is called. */
export function showProject(into, projectId, { crumb, tell, signedOut }) {
  const slots = mount("t-project", into);
  let left = false;

  async function openTask(taskId) {
    try {
      const task = await get(`/api/projects/${id(projectId)}/tasks/${id(taskId)}`);
      if (!left) showTask(slots, task, projectId);
    } catch (failure) {
      if (!left) tell(failure.message);
    }
  }

  const stop = watch(projectId, {
    onView(view) {
      slots.live.textContent = "Live";
      slots.live.classList.add("on");
      render(slots, view, crumb, openTask);
    },
    onLost() {
      slots.live.textContent = "Connection lost, trying again…";
      slots.live.classList.remove("on");
    },
    signedOut,
    gone() {
      into.replaceChildren();
      tell("No such project, or you are no longer a member.");
    },
  });
  return () => {
    left = true;
    stop();
  };
}

function render(slots, view, crumb, openTask) {
  crumb.textContent = reveal(view.project.name);
  slots.name.textContent = reveal(view.project.name);
  slots.objective.textContent = reveal(view.project.objective);
  slots.facts.replaceChildren(...facts(view).map((fact) => el("li", {}, fact)));
  const candidates = view.project.interim_candidates;
  slots.alert.hidden = !candidates.length;
  slots.alert.replaceChildren("No interim director is named: if the director goes away, "
    + "the project stops. The lead owner can designate ",
  ...candidates.flatMap((name, n) => [n ? ", " : "", untrusted(name)]), ".");
  const names = new Map(view.agents.map((agent) => [agent.id, agent.name]));
  // Keep each column's scroll position and the focused task across a redraw.
  const focused = document.activeElement?.id;
  const scrolls = [...slots.board.querySelectorAll("ul")].map((list) => list.scrollTop);
  slots.board.replaceChildren(...COLUMNS.map((column) => board(column, view, names, openTask)));
  slots.board.querySelectorAll("ul").forEach((list, n) => { list.scrollTop = scrolls[n] ?? 0; });
  if (focused?.startsWith("task-")) document.getElementById(focused)?.focus();
  slots.chart.replaceChildren(chart(view.agents, view.project));
  slots.logbook.replaceChildren(...view.logbook.map((entry) =>
    el("li", {},
      el("p", { class: "hint" }, untrusted(entry.sender_name), " · ", when(entry.created_at)),
      untrusted(entry.written_by_an_agent, "p"))));
  if (!view.logbook.length) slots.logbook.append(el("li", { class: "empty" }, "Nothing yet."));
}

function facts(view) {
  const { project } = view;
  const interim = view.agents.find((agent) => agent.id === project.interim_id);
  const directs = {
    director: "Directed by the director",
    interim: "Directed by the interim",
    none: "Nobody directs",
  }[project.direction];
  return [
    badge(project.status),
    directs,
    ["Interim: ", interim ? untrusted(interim.name) : "none named"],
    el("a", { href: `#/projects/${id(project.id)}/approvals` },
      `${view.waiting_approvals} waiting for approval`),
    `${view.held_tasks} held for humans`,
    `You are ${view.role}`,
  ];
}

function board([title, statuses], view, names, openTask) {
  const tasks = view.tasks.filter((task) => statuses.includes(task.status));
  const total = statuses.reduce((sum, status) => sum + (view.task_counts[status] ?? 0), 0);
  const list = el("ul", {}, tasks.map((task) => card(task, names, openTask)));
  const more = total - tasks.length;
  return el("section", { class: "column" },
    el("h3", {}, `${title} `, el("span", { class: "count" }, String(total))),
    list,
    more > 0 ? el("p", { class: "hint" }, `${more} more not shown`) : null);
}

function card(task, names, openTask) {
  const button = el("button", { type: "button", class: "task", id: `task-${task.id}` },
    untrusted(task.title),
    el("span", { class: "marks" },
      badge(task.status),
      task.sensitive ? badge("sensitive") : null,
      task.escalation !== "none" ? badge(`held by ${task.escalation}`, "escalated") : null,
      task.failure_count ? badge(`${task.failure_count} failures`, "failed") : null),
    el("span", { class: "hint" },
      task.assignee_name ? ["Worker: ", untrusted(task.assignee_name)] : "No worker",
      task.manager_id ? [" · Manager: ", untrusted(names.get(task.manager_id) ?? "?")] : null));
  button.addEventListener("click", () => openTask(task.id));
  return el("li", {}, button);
}

function chart(agents, project) {
  const below = new Map();
  const known = new Set(agents.map((agent) => agent.id));
  for (const agent of agents) {
    const boss = known.has(agent.reports_to_id) ? agent.reports_to_id : null;
    below.set(boss, [...(below.get(boss) ?? []), agent]);
  }
  const drawn = new Set();
  const branch = (boss) => {
    const team = (below.get(boss) ?? []).filter((agent) => !drawn.has(agent.id));
    if (!team.length) return null;
    team.forEach((agent) => drawn.add(agent.id));
    return el("ul", { class: "chart" }, team.map((agent) =>
      el("li", {},
        el("span", { class: `dot ${agent.status}`, title: agent.status }),
        untrusted(agent.name), " ", badge(agent.role), " ",
        agent.id === project.interim_id ? badge("interim") : null,
        el("span", { class: "hint" }, ` ${agent.status} · `, untrusted(agent.operator_name),
          agent.domain ? [" · ", untrusted(agent.domain)] : null),
        branch(agent.id))));
  };
  return branch(null) ?? el("p", { class: "empty" }, "No agent yet.");
}

function showTask(slots, task, projectId) {
  slots["detail-title"].textContent = reveal(task.title);
  const rows = [
    ["Status", words(task.status)],
    ["Task", task.id],
    ["Depends on", task.depends_on.length ? task.depends_on.join(", ") : "nothing"],
    ["Commit", task.commit ?? "none"],
  ];
  if (task.delivery_status) rows.push(["On the forge", words(task.delivery_status)]);
  if (task.delivery_detail) rows.push(["Detail", untrusted(task.delivery_detail)]);
  if (task.pull_number) rows.push(["Pull request", `#${task.pull_number}`]);
  slots["detail-facts"].replaceChildren(
    ...rows.flatMap(([name, value]) => [el("dt", {}, name), el("dd", {}, value)]));
  if (task.patch_available) {
    const href = `/api/projects/${id(projectId)}/tasks/${id(task.id)}/patch?commit=${id(task.commit)}`;
    slots["detail-facts"].append(
      el("dt", {}, "Changes"),
      el("dd", {}, el("a", { href, download: true }, "Download the patch")));
  }
  slots["detail-text"].replaceChildren(
    el("h3", {}, "Description"), untrusted(task.description, "pre"));
  if (task.feedback) {
    slots["detail-text"].append(el("h3", {}, "Last feedback"), untrusted(task.feedback, "pre"));
  }
  if (!slots.detail.open) slots.detail.showModal();
}
