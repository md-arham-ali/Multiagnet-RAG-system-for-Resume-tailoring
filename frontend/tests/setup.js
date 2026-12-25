// Every test starts signed out, with empty storage, no network and no module
// state left by the one before (files are isolated by Vitest; this covers tests).
import { afterEach, beforeEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";
import { setToken, setUnauthorizedHandler } from "../src/api.js";

beforeEach(() => {
  localStorage.clear();
  // A request no test answered must fail loudly, not leave the machine.
  vi.stubGlobal("fetch", vi.fn(async (url) => {
    throw new Error(`unmocked request: ${url}`);
  }));
});

afterEach(() => {
  cleanup();
  setToken(null);
  setUnauthorizedHandler(null);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});
