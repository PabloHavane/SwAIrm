// The live view of a project: the server sends it whole, each time it changes.

import { id } from "./api.js";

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
    // Trying again calls no API route: it would count as the operator's activity.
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
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, MAX_DELAY);
    });
  }

  connect();
  return () => {
    left = true;
    clearTimeout(timer);
    socket.close();
  };
}
