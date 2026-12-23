// The requests that wait for a human, and the page where one is decided.

import { call, get, id } from "./api.js";
import { badge, el, mount, reveal, untrusted, when, words } from "./dom.js";
import { watch } from "./live.js";

const MAY_DECIDE = new Set(["owner", "maintainer"]);
const MAX_PATCH_SHOWN = 300_000;
// The server keeps this many paths per rule (MAX_SHOWN in analysis.py).
const MAX_PATHS = 20;

const KINDS = {
  plan: "Plan",
  reorganization: "Reorganization",
  sensitive_action: "Sensitive work",
  merge_main: "Merge into main",
};
const EFFECTS = {
  plan: "Approving creates these tasks. Agents then start working on them.",
  reorganization: "Approving moves these agents in the organization chart.",
  sensitive_action: "Approving lets the server merge this commit into develop.",
  merge_main: "Approving records the decision. A human then merges into main on the forge.",
};
// The sensitive-action rules (docs/security.md).
const RULES = {
  S1: "CI or automation configuration. The server will not merge it: apply the patch yourself.",
  S2: "Dependencies",
  S3: "Instructions for agents",
  S4: "License or legal files",
  S5: "Binary files, links or executable files",
  S6: "Paths declared sensitive by the project",
  S7: "The server could not analyse this work",
  S8: "Quality checks, or files that the CI runs",
  S9: "Build or deployment files",
  large_diff: "A very large change",
  flag: "Flagged by a reviewer, or reviewed by an agent of the author's own operator",
};

const listHref = (projectId) => `#/projects/${id(projectId)}/approvals`;

/** The pending requests, kept up to date by the live view. */
export function showApprovals(into, projectId, { crumb, tell, signedOut }) {
  const slots = mount("t-approvals", into);
  slots.back.setAttribute("href", `#/projects/${id(projectId)}`);
  return watch(projectId, {
    onView(view) {
      tell(null);
      crumb.textContent = reveal(view.project.name);
      slots.empty.hidden = view.approvals.length > 0;
      slots.list.replaceChildren(...view.approvals.map((approval) =>
        el("li", { class: "card" },
          el("a", { href: `${listHref(projectId)}/${id(approval.id)}` }, KINDS[approval.kind]),
          approval.task_title === null ? null : [" ", untrusted(approval.task_title)],
          el("p", { class: "hint" },
            "Asked by ", untrusted(approval.requested_by_name), " · ",
            when(approval.requested_at)),
          el("p", { class: "hint" }, deadline(approval.takeover_at)))));
      const more = view.waiting_approvals - view.approvals.length;
      slots.more.textContent = more > 0 ? `${more} more not shown` : "";
    },
    onLost: () => tell("Connection lost, trying again…"),
    signedOut,
    gone() {
      into.replaceChildren();
      tell("No such project, or you are no longer a member.");
    },
  });
}

/** Waiting never approves: the only deadline lets any maintainer decide on a plan. */
function deadline(takeoverAt) {
  if (!takeoverAt) return el("span", {}, "No deadline: it waits for a decision.");
  const since = new Date(takeoverAt) <= new Date();
  return el("span", {},
    `Any owner or maintainer may decide ${since ? "since" : "from"} `, when(takeoverAt));
}

/** One request, as it was read: the decision is about what this page shows. */
export function showApproval(into, projectId, approvalId, { crumb, tell }) {
  let left = false;
  const url = `/api/projects/${id(projectId)}/approvals/${id(approvalId)}`;

  async function load() {
    const [project, approval] = await Promise.all([
      get(`/api/projects/${id(projectId)}`),
      get(url),
    ]);
    const work = approval.kind === "sensitive_action" ? await readWork(projectId, approval) : null;
    if (left) return;
    crumb.textContent = reveal(project.name);
    render(mount("t-approval", into), project, approval, work, decide);
  }

  async function decide(approval, choice, comment) {
    await call("POST", `${url}/decision`, {
      decision: choice,
      comment: comment || null,
      commit_sha: approval.commit_sha,
      also_finishes: approval.also_finishes,
      placements: approval.placements,
    });
    if (left) return;
    const recorded = `Your decision is recorded: ${choice === "approve" ? "approved" : "rejected"}.`;
    try {
      await load();
    } catch {
      if (!left) into.replaceChildren();
      if (!left) tell(`${recorded} Reload the page to see it.`);
      return;
    }
    if (!left) tell(recorded);
  }

  return { ready: load(), leave: () => { left = true; } };
}

/** The task, and its patch at the very commit to decide on. */
async function readWork(projectId, approval) {
  const base = `/api/projects/${id(projectId)}/tasks/${id(approval.task_id)}`;
  const task = await get(base);
  if (!task.patch_available || task.commit !== approval.commit_sha) return { task, patch: null };
  const href = `${base}/patch?commit=${id(approval.commit_sha)}`;
  try {
    const response = await fetch(href, { credentials: "same-origin", redirect: "error" });
    if (response.ok) return { task, href, patch: await response.text() };
    return { task, patch: null, failed: response.status !== 404 };
  } catch {
    return { task, patch: null, failed: true };
  }
}

function render(slots, project, approval, work, decide) {
  slots.back.setAttribute("href", listHref(project.id));
  slots.kind.textContent = KINDS[approval.kind];
  slots.state.replaceChildren(badge(approval.decision));
  slots.effect.textContent = effect(approval);
  slots.facts.replaceChildren(...rows(approval).flatMap(([name, value]) =>
    [el("dt", {}, name), el("dd", {}, value)]));
  slots.rules.replaceChildren(...approval.matched_rules.map((rule) =>
    el("li", {}, badge(rule, "sensitive"), " ", RULES[rule] ?? "")));
  slots.found.replaceChildren(...found(approval, work));
  slots.words.replaceChildren(...agentWords(approval, work));
  decision(slots, project, approval, work, decide);
}

function effect(approval) {
  if (approval.matched_rules.includes("S1")) {
    return "Approving finishes the task without a merge: apply the patch with your own forge account.";
  }
  if (approval.kind === "sensitive_action" && approval.approving_merges !== true) {
    return "Approving finishes the task. The server merges nothing: no repository is connected.";
  }
  return EFFECTS[approval.kind];
}

function rows(approval) {
  const list = [
    ["Asked by", untrusted(approval.requested_by_name)],
    ["Asked at", when(approval.requested_at)],
  ];
  if (approval.commit_sha) list.push(["Commit", approval.commit_sha]);
  if (approval.task_id) list.push(["Task", approval.task_id]);
  if (approval.decision === "pending") list.push(["Deadline", deadline(approval.takeover_at)]);
  if (approval.decided_at) {
    const by = approval.decided_by_name;
    list.push(["Decided", [when(approval.decided_at), " by ", by ? untrusted(by) : "the server"]]);
  }
  if (approval.comment) list.push(["Comment", untrusted(approval.comment)]);
  return list;
}

/** What the server established itself. */
function found(approval, work) {
  const parts = [];
  const { analysis } = approval;
  if (analysis?.analysed) {
    parts.push(el("p", {},
      `${analysis.files} files, ${analysis.added_lines} lines added,`
      + ` ${analysis.deleted_lines} deleted, ${analysis.deleted_files} files deleted.`));
  }
  for (const [rule, paths] of Object.entries(analysis?.matches ?? {})) {
    parts.push(el("p", {}, `${rule}: `, paths.flatMap((path, n) =>
      [n ? ", " : null, el("code", {}, untrusted(path))])));
    if (paths.length >= MAX_PATHS) {
      parts.push(el("p", { class: "warn" },
        `Only the first ${MAX_PATHS} paths are kept for ${rule}: others may match. Read the changes.`));
    }
  }
  if (approval.also_finishes.length) {
    parts.push(el("p", { class: "warn" },
      "Approving also finishes these split tasks, which have no review of their own: ",
      approval.also_finishes.join(", ")));
  }
  if (approval.kind === "reorganization") parts.push(places(approval));
  if (approval.kind === "merge_main") {
    parts.push(el("p", { class: "warn" },
      "This page does not show what this commit holds: read it on the forge before you decide."));
  }
  if (work) parts.push(patch(work));
  return parts;
}

function places(approval) {
  if (approval.placements === null) {
    return el("p", { class: "hint" }, approval.decision === "pending"
      ? "This request names an agent that the server does not know: reject it."
      : "This request is settled: the audit log says what was done.");
  }
  const place = (at) => el("td", {}, words(at.agent_role),
    at.superior_name === null ? null
      : [" under ", untrusted(at.superior_name), " (", untrusted(at.superior_operator), ")"],
    at.domain ? [" · ", untrusted(at.domain)] : null);
  const head = ["Agent", "Operator", "Now", "Then"].map((name) => el("th", {}, name));
  return el("div", { class: "scroll" }, el("table", {},
    el("thead", {}, el("tr", {}, head)),
    el("tbody", {}, approval.placements.map((change) => el("tr", {},
      el("td", {}, untrusted(change.agent_name)),
      el("td", {}, untrusted(change.operator_name)),
      place(change.current),
      place(change.new))))));
}

function patch({ href, patch: text, failed }) {
  if (failed) {
    return el("p", { class: "warn" }, "The changes could not be loaded: reload the page.");
  }
  if (text === null) {
    return el("p", { class: "warn" },
      "The server has no diff to show for this commit: read the work elsewhere before you decide.");
  }
  const cut = text.length > MAX_PATCH_SHOWN;
  return el("details", { open: true },
    el("summary", {}, "Changes"),
    el("p", { class: "hint" },
      "Computed by the server, from files written by an agent. ",
      el("a", { href, download: true }, "Download the patch")),
    cut ? el("p", { class: "warn" }, "Too long to show in full: download it to read the rest.")
      : null,
    untrusted(text.slice(0, MAX_PATCH_SHOWN), "pre"));
}

/** What agents wrote: apart, and never mixed with what the server says. */
function agentWords(approval, work) {
  const { justification, payload } = approval.written_by_an_agent;
  const parts = [el("h3", {}, "Justification"), untrusted(justification ?? "none", "pre")];
  if (work) {
    parts.push(el("h3", {}, "Task"), untrusted(work.task.title, "p"),
      untrusted(work.task.description, "pre"));
  }
  if (approval.kind === "plan" && Array.isArray(payload?.tasks)) {
    parts.push(el("h3", {}, `${payload.tasks.length} tasks`), el("ol", { class: "plan" },
      payload.tasks.map((task) => el("li", {},
        untrusted(`${task.key}: ${task.title}`, "p"),
        untrusted(task.description, "pre"),
        task.depends_on?.length
          ? el("p", { class: "hint" }, "After: ", untrusted(task.depends_on.join(", ")))
          : null))));
  }
  return parts;
}

function decision(slots, project, approval, work, decide) {
  const { form, why } = slots;
  if (approval.decision !== "pending" || !MAY_DECIDE.has(project.role)) {
    form.replaceWith(el("p", { class: "hint" }, approval.decision === "pending"
      ? "Only owners and maintainers decide." : "This request is settled."));
    return;
  }
  const comment = form.elements.namedItem("comment");
  const error = form.querySelector(".error");
  if (approval.you_may_not_approve) {
    form.querySelector("[value=approve]").remove();
    why.textContent = `You may reject, not approve: ${approval.you_may_not_approve}`;
  } else if (work?.failed) {
    form.querySelector("[value=approve]").remove();
    why.textContent = "You may not approve changes that could not be loaded: reload the page.";
  }
  const buttons = [...form.querySelectorAll("button")];
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const choice = event.submitter?.value;
    if (choice !== "approve" && choice !== "reject") return;
    error.textContent = "";
    if (choice === "reject" && !comment.value.trim()) {
      error.textContent = "Say why: a comment is required to reject.";
      comment.focus();
      return;
    }
    buttons.forEach((button) => { button.disabled = true; });
    try {
      await decide(approval, choice, comment.value.trim());
    } catch (failure) {
      error.textContent = failure.status === 409
        ? `${failure.message} Reload the page before you decide.` : failure.message;
      buttons.forEach((button) => { button.disabled = false; });
    }
  });
}
