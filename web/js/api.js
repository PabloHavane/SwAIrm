// Calls to the server's API. The session is in a cookie that scripts cannot read; the CSRF
// token is kept in memory only.

let csrf = null;

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

export function remember(session) {
  csrf = session ? session.csrf_token : null;
}

export async function call(method, path, body) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      redirect: "error",
    });
  } catch {
    throw new ApiError(0, "The server cannot be reached.");
  }
  if (response.status === 204) return null;
  let answer = null;
  try {
    answer = await response.json();
  } catch {
    // Not JSON: a proxy's error page, for example.
  }
  if (!response.ok) {
    const detail = answer && typeof answer.detail === "string" ? answer.detail : null;
    throw new ApiError(response.status, detail ?? `The server refused (${response.status}).`);
  }
  return answer;
}

export const get = (path) => call("GET", path);

/** One segment of a URL, from an id. */
export const id = (value) => encodeURIComponent(value);
