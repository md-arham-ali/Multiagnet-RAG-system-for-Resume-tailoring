// A fake server at the fetch boundary, so api.js runs for real.
import { vi } from "vitest";

export function reply(status, body) {
  const text = body === undefined ? "" : typeof body === "string" ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
    json: async () => JSON.parse(text),
    blob: async () => new Blob([text]),
  };
}

// routes: {"GET /runs": body | (call) => reply(...) | body}. The key is matched
// with the query string first, then without it. A function may be async, and may
// throw to act as an unreachable server. Returns {calls, on}.
export function mockApi(routes = {}) {
  const calls = [];
  const fetch = vi.fn(async (url, init = {}) => {
    const full = String(url).replace(/^\/api/, "");
    const method = init.method || "GET";
    const call = {
      method,
      path: full.split("?")[0],
      full,
      body: init.body === undefined ? undefined : JSON.parse(init.body),
      auth: init.headers?.authorization ?? null,
    };
    calls.push(call);
    const key = [`${method} ${full}`, `${method} ${call.path}`].find((k) => k in routes);
    if (!key) return reply(404, { detail: `no mock for ${method} ${full}` });
    const answer = typeof routes[key] === "function" ? await routes[key](call) : routes[key];
    return answer && typeof answer.text === "function" ? answer : reply(200, answer);
  });
  vi.stubGlobal("fetch", fetch);
  return {
    calls,
    on: (key, answer) => {
      routes[key] = answer;
    },
    sent: (method, path) => calls.filter((c) => c.method === method && c.path === path),
  };
}

// A promise a test settles by hand, for the races.
export function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, no) => {
    resolve = ok;
    reject = no;
  });
  return { promise, resolve, reject };
}

// jsdom has no EventSource. install() returns the list of streams opened;
// stream.send(event) delivers one, stream.fail() drops it.
export function installEventSource() {
  const streams = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.closed = false;
      streams.push(this);
    }
    close() {
      this.closed = true;
    }
    send(event) {
      this.onmessage?.({ data: JSON.stringify(event) });
    }
    fail() {
      this.onerror?.();
    }
  }
  vi.stubGlobal("EventSource", FakeEventSource);
  return streams;
}
