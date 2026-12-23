// Session and navigation: `#/` lists the projects, `#/projects/<id>` shows one,
// `…/approvals` its pending requests and `…/approvals/<id>` one of them; `#/agents` the
// operator's own agents.

import { ApiError, call, get, remember } from "./api.js";
import { showApproval, showApprovals } from "./approvals.js";
import { showControls } from "./controls.js";
import { badge, el, mount, untrusted } from "./dom.js";
import { showProject } from "./project.js";

const main = document.getElementById("main");
const crumb = document.getElementById("crumb");
const who = document.getElementById("who");
const signOut = document.getElementById("sign-out");
const ownAgents = document.getElementById("own-agents");
const notice = document.getElementById("notice");

const ROUTE = /^#\/projects\/([0-9a-f-]{36})(?:\/(approvals)(?:\/([0-9a-f-]{36}))?)?$/;

let leave = () => {};
let shown = 0;

export function tell(message) {
  notice.textContent = message ?? "";
  notice.hidden = !message;
}

function signedIn(session) {
  remember(session);
  who.textContent = session ? session.display_name : "";
  signOut.hidden = !session;
  ownAgents.hidden = !session;
}

function showSignIn(message) {
  signedIn(null);
  crumb.textContent = "";
  mount("t-sign-in", main);
  tell(message);
  const form = document.getElementById("sign-in");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = form.querySelector(".error");
    const button = form.querySelector("button");
    error.textContent = "";
    button.disabled = true;
    const fields = new FormData(form);
    try {
      signedIn(await call("POST", "/api/auth/login", {
        email: fields.get("email"),
        password: fields.get("password"),
      }));
      await navigate();
    } catch (failure) {
      error.textContent = failure.message;
      button.disabled = false;
    }
  });
}

async function showProjects(turn) {
  const projects = await get("/api/projects");
  if (turn !== shown) return;
  const slots = mount("t-projects", main);
  crumb.textContent = "";
  slots.empty.hidden = projects.length > 0;
  slots.list.append(...projects.map((project) =>
    el("li", { class: "card" },
      el("a", { href: `#/projects/${encodeURIComponent(project.id)}` }, untrusted(project.name)),
      " ", badge(project.status), " ",
      el("span", { class: "hint" }, `You are ${project.role}`))));
}

async function navigate() {
  const turn = ++shown;
  leave();
  leave = () => {};
  tell(null);
  const [, projectId, page, approvalId] = ROUTE.exec(location.hash) ?? [];
  const context = {
    crumb,
    tell,
    signedOut: () => {
      if (turn === shown) showSignIn("Your session ended. Sign in again.");
    },
  };
  try {
    if (approvalId) {
      const one = showApproval(main, projectId, approvalId, context);
      leave = one.leave;
      await one.ready;
    } else if (page) {
      leave = showApprovals(main, projectId, context);
    } else if (projectId) {
      leave = showProject(main, projectId, context);
    } else if (location.hash === "#/agents") {
      const controls = showControls(main, context);
      leave = controls.leave;
      await controls.ready;
    } else {
      await showProjects(turn);
    }
  } catch (failure) {
    if (turn !== shown) return;
    if (failure instanceof ApiError && failure.status === 401) showSignIn(null);
    else tell(failure.message);
  }
}

signOut.addEventListener("click", async () => {
  try {
    await call("POST", "/api/auth/logout");
  } catch (failure) {
    if (failure.status !== 401) {
      tell(failure.message);
      return;
    }
  }
  shown += 1;
  leave();
  leave = () => {};
  showSignIn(null);
});

window.addEventListener("hashchange", navigate);

try {
  signedIn(await get("/api/auth/session"));
  await navigate();
} catch (failure) {
  if (failure.status === 401) showSignIn(null);
  else tell(failure.message);
}
