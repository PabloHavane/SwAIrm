// The live view of a project: the server sends it whole, each time it changes.

import { get, id } from "./api.js";

const SIGNED_OUT = 4401;
const NOT_A_MEMBER = 4404;
const FIRST_DELAY = 1000;
const MAX_DELAY = 60_000;

/**
 * Call `onView` with each view until the returned function is called. `onLost` says that
 * the connection is being tried again; `signedOut` and `gone` end it.
 */
export function watch(projectId, { onView, onLost, signedOut, gone }) {
  let socket = null;
  let timer = null;
  let delay = FIRST_DELAY;
  let left = false;

  function connect() {
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${scheme}//${location.host}/api/projects/${id(projectId)}/live`);
    socket.addEventListener("message", (event) => {
      if (left) return;
      delay = FIRST_DELAY;
      onView(JSON.parse(event.data));
    });
    socket.addEventListener("close", (event) => {
      if (left) return;
      if (event.code === SIGNED_OUT) return signedOut();
      if (event.code === NOT_A_MEMBER) return gone();
      onLost();
      timer = setTimeout(retry, delay);
      delay = Math.min(delay * 2, MAX_DELAY);
    });
  }

  // A refused handshake says nothing to the page: ask the API whether the session holds.
  async function retry() {
    try {
      await get("/api/auth/session");
    } catch (failure) {
      if (left) return;
      if (failure.status === 401) return signedOut();
    }
    if (!left) connect();
  }

  connect();
  return () => {
    left = true;
    clearTimeout(timer);
    socket.close();
  };
}
