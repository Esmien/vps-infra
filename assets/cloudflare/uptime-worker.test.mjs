// Unit tests for the Cloudflare uptime worker. No network, no Cloudflare account:
// fetch, KV and the clock are mocked.
// Run from the repo root: node --test assets/cloudflare/uptime-worker.test.mjs

import test from "node:test";
import assert from "node:assert/strict";
import worker from "./uptime-worker.js";

const T0 = Date.parse("2026-12-18T12:00:00Z");
const MIN = 60 * 1000;
const HOUR = 3600 * 1000;

function makeEnv({ state = null } = {}) {
  const store = new Map();
  if (state !== null) store.set("state", state);
  const kv = {
    reads: 0,
    writes: 0,
    store,
    async get(key) {
      kv.reads++;
      return store.has(key) ? store.get(key) : null;
    },
    async put(key, value) {
      kv.writes++;
      store.set(key, value);
    },
  };
  return { env: { STATE: kv, TG_BOT_TOKEN: "test-token" }, kv };
}

function makeFetch({ healthy = true } = {}) {
  const ctl = { healthy, alerts: [] };
  ctl.fetch = async (url, init) => {
    const u = String(url);
    if (u.startsWith("https://api.telegram.org/")) {
      ctl.alerts.push(new URLSearchParams(init.body).get("text"));
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (ctl.healthy) {
      if (u.includes("llm.esmien.ru")) return new Response("ok", { status: 200 });
      return new Response("forbidden", { status: 403 });
    }
    if (u.includes("llm.esmien.ru")) return new Response("bad gateway", { status: 502 });
    throw new TypeError("fetch failed");
  };
  return ctl;
}

async function withMocks(ctl, fn) {
  const origFetch = globalThis.fetch;
  const origNow = Date.now;
  const origSetTimeout = globalThis.setTimeout;
  let clock = T0;
  globalThis.fetch = ctl.fetch;
  Date.now = () => clock;
  // probe() sleeps 4 s between the two attempts; collapse sleeps to keep tests fast.
  globalThis.setTimeout = (cb, _ms, ...args) => origSetTimeout(cb, 0, ...args);
  try {
    await fn({ tick: (ms) => (clock += ms), now: () => clock });
  } finally {
    globalThis.fetch = origFetch;
    Date.now = origNow;
    globalThis.setTimeout = origSetTimeout;
  }
}

async function run(env) {
  const res = await worker.fetch(new Request("https://hermes-uptime.esmien-hermes.workers.dev/"), env, {
    waitUntil() {},
  });
  return res.json();
}

const readState = (kv) => JSON.parse(kv.store.get("state"));

test("healthy check: no KV write, action none", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: true });
  await withMocks(ctl, async () => {
    const out = await run(env);
    assert.equal(out.action, "none");
    assert.equal(kv.writes, 0);
    assert.equal(kv.reads, 1);
    assert.equal(ctl.alerts.length, 0);
    assert.deepEqual(out.results.map((r) => r.ok), [true, true]);
  });
});

test("a whole day of healthy checks (1440) makes zero writes", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: true });
  await withMocks(ctl, async ({ tick }) => {
    for (let i = 0; i < 1440; i++) {
      const out = await run(env);
      assert.equal(out.action, "none");
      tick(MIN);
    }
    assert.equal(kv.writes, 0); // old code wrote 1440 times here, past the 1000/day KV limit
    assert.equal(ctl.alerts.length, 0);
  });
});

test("first failure: one alert, one KV write with status fail", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: false });
  await withMocks(ctl, async ({ now }) => {
    const out = await run(env);
    assert.equal(out.action, "alert");
    assert.equal(kv.writes, 1);
    assert.equal(ctl.alerts.length, 1);
    assert.match(ctl.alerts[0], /VPS не отвечает/);
    assert.match(ctl.alerts[0], /origin\/webui -> 502/);
    assert.match(ctl.alerts[0], /cloudflare\/webui -> net:/);
    const st = readState(kv);
    assert.equal(st.status, "fail");
    assert.equal(st.last_alert, now());
  });
});

test("failure repeated inside the 6h window: silent and no writes", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: false });
  await withMocks(ctl, async ({ tick, now }) => {
    await run(env);
    assert.equal(kv.writes, 1);
    const lastAlert = readState(kv).last_alert;
    for (let i = 0; i < 60; i++) {
      tick(MIN);
      const out = await run(env);
      assert.equal(out.action, "none");
    }
    assert.ok(now() - lastAlert < 6 * HOUR);
    assert.equal(kv.writes, 1);
    assert.equal(ctl.alerts.length, 1);
  });
});

test("failure still ongoing at 6h: re-alert and one more write", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: false });
  await withMocks(ctl, async ({ tick }) => {
    await run(env);
    const lastAlert = readState(kv).last_alert;
    tick(6 * HOUR);
    const out = await run(env);
    assert.equal(out.action, "alert");
    assert.equal(kv.writes, 2);
    assert.equal(ctl.alerts.length, 2);
    assert.match(ctl.alerts[1], /всё ещё не отвечает \(360 мин\)/);
    assert.equal(readState(kv).last_alert, lastAlert + 6 * HOUR);
  });
});

test("recovery after failure: recovery message and state back to ok", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: false });
  await withMocks(ctl, async ({ tick }) => {
    await run(env);
    const lastAlert = readState(kv).last_alert;
    ctl.healthy = true;
    tick(15 * MIN);
    const out = await run(env);
    assert.equal(out.action, "recovery");
    assert.equal(kv.writes, 2);
    assert.equal(ctl.alerts.length, 2);
    assert.match(ctl.alerts[1], /снова отвечает \(простой ~15 мин\)/);
    const st = readState(kv);
    assert.equal(st.status, "ok");
    assert.equal(st.last_alert, 0);
    assert.ok(st.last_alert === 0 && lastAlert > 0);
  });
});

test("healthy checks after recovery: no writes", async () => {
  const { env, kv } = makeEnv();
  const ctl = makeFetch({ healthy: false });
  await withMocks(ctl, async ({ tick }) => {
    await run(env); // fail -> write
    ctl.healthy = true;
    tick(MIN);
    await run(env); // recovery -> write
    assert.equal(kv.writes, 2);
    for (let i = 0; i < 120; i++) {
      tick(MIN);
      const out = await run(env);
      assert.equal(out.action, "none");
    }
    assert.equal(kv.writes, 2);
    assert.equal(ctl.alerts.length, 2);
  });
});
