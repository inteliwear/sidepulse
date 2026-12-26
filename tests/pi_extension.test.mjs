import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import sidepulse from "../extensions/sidepulse.ts";

function harness(execute = () => 0) {
  const handlers = new Map();
  const reports = [];
  sidepulse({
    on: (event, handler) => handlers.set(event, handler),
    exec: async (command, args) => {
      assert.equal(command, "sidepulse");
      const state = args[args.indexOf("--state") + 1];
      reports.push(state);
      return { code: await execute(state) };
    },
  });
  return { reports, emit: (event, payload) => handlers.get(event)(payload) };
}

async function waitForReports(reports, count) {
  for (let tries = 0; tries < 100 && reports.length < count; tries++) await delay(10);
  assert.equal(reports.length, count);
}

test("retries a nonzero CLI result, then deduplicates the acknowledged state", async () => {
  let completions = 0;
  const { emit, reports } = harness((state) => state === "done" && ++completions === 1 ? 1 : 0);
  emit("agent_start");
  await waitForReports(reports, 1);
  emit("agent_settled", { aborted: false });
  await waitForReports(reports, 3);
  emit("agent_settled", { aborted: false });
  await emit("session_shutdown");
  assert.deepEqual(reports, ["working", "done", "done", "clear"]);
});

test("bounds retries, but a later repeat of an unacknowledged state can send again", async () => {
  let available = false;
  const { emit, reports } = harness(() => available ? 0 : 1);
  emit("agent_start");
  await waitForReports(reports, 2);
  available = true;
  emit("agent_start");
  await waitForReports(reports, 3);
  await emit("session_shutdown");
  assert.deepEqual(reports, ["working", "working", "working", "clear"]);
});

test("does not retry a failed report superseded while it was in flight", async () => {
  let failWorking;
  const { emit, reports } = harness((state) => state === "working"
    ? new Promise((resolve) => { failWorking = resolve; }) : 0);
  emit("agent_start");
  await waitForReports(reports, 1);
  emit("agent_settled", { aborted: false });
  failWorking(1);
  await waitForReports(reports, 2);
  await emit("session_shutdown");
  assert.deepEqual(reports, ["working", "done", "clear"]);
});

for (const [event, aborted, outcome] of [
  ["session_compact", false, "done"],
  ["session_compact_failed", false, "error"],
  ["session_compact_failed", true, "idle"],
]) {
  test(`manual compaction reports working, then ${outcome}`, async () => {
    const { emit, reports } = harness();
    emit("session_before_compact", { reason: "manual" });
    await waitForReports(reports, 1);
    emit(event, { reason: "manual", aborted });
    await waitForReports(reports, 2);
    await emit("session_shutdown");
    assert.deepEqual(reports, ["working", outcome, "clear"]);
  });
}

test("successful overflow compaction stays working through the retry", async () => {
  const { emit, reports } = harness();
  emit("agent_start");
  await waitForReports(reports, 1);
  emit("message_end", { message: { role: "assistant", stopReason: "error" } });
  emit("session_before_compact", { reason: "overflow", willRetry: true });
  emit("session_compact", { reason: "overflow", willRetry: true });
  await delay(0);
  assert.deepEqual(reports, ["working"]);
  emit("agent_start");
  emit("message_end", { message: { role: "assistant", stopReason: "stop" } });
  emit("agent_settled", { aborted: false });
  await waitForReports(reports, 2);
  await emit("session_shutdown");
  assert.deepEqual(reports, ["working", "done", "clear"]);
});

test("automatic compaction failure is reported when the run settles", async () => {
  const { emit, reports } = harness();
  emit("agent_start");
  await waitForReports(reports, 1);
  emit("session_before_compact", { reason: "threshold" });
  emit("session_compact_failed", { reason: "threshold", aborted: false });
  await delay(0);
  assert.deepEqual(reports, ["working"]);
  emit("agent_settled", { aborted: false });
  await waitForReports(reports, 2);
  await emit("session_shutdown");
  assert.deepEqual(reports, ["working", "error", "clear"]);
});
