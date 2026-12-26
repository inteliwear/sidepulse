import { randomUUID } from "node:crypto";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

type State = "idle" | "working" | "blocked" | "done" | "error" | "clear";

export default function sidepulse(pi: ExtensionAPI) {
  // Distinguish concurrent Pi instances, even when they resume the same session.
  const scope = `pi-${randomUUID()}`;
  let state: State = "idle";
  let failed = false;
  let blocked: "permission" | "question" | undefined;
  let acknowledged: string | undefined;
  let desired: { key: string; args: string[] } | undefined;
  let sending: Promise<void> | undefined;
  let closed = false;

  async function send() {
    // Serialize submissions so a slow working report cannot overwrite done or clear.
    while (desired && desired.key !== acknowledged) {
      const target = desired;
      for (let attempt = 0; attempt < 2 && desired === target; attempt++) {
        try {
          const result = await pi.exec("sidepulse", target.args, { timeout: 1000, maxBuffer: 8192 });
          if (result.code === 0) {
            acknowledged = target.key;
            break;
          }
        } catch {
          // Best effort: a missing CLI or unavailable daemon must not interrupt Pi.
        }
        // A failed CLI call might still have reached the daemon before it timed out.
        acknowledged = undefined;
        if (attempt === 0 && desired === target) {
          await new Promise<void>((resolve) => setTimeout(resolve, 150));
        }
      }
      if (desired === target) break;
    }
    sending = undefined;
  }

  function report(next: State, kind?: typeof blocked) {
    const key = kind ?? next;
    if (desired?.key !== key) {
      const args = ["report", "--scope", scope, "--app", "pi", "--state", next];
      if (kind) args.push("--kind", kind);
      desired = { key, args };
    }
    if (key !== acknowledged) sending ??= Promise.resolve().then(send);
  }

  function update() {
    if (!closed) report(blocked ? "blocked" : state, blocked);
  }

  pi.on("agent_start", () => {
    failed = false;
    state = "working";
    update();
  });

  pi.on("message_end", (event) => {
    if (event.message.role === "assistant") failed = event.message.stopReason === "error";
  });

  pi.on("agent_settled", (event) => {
    state = event.aborted ? "idle" : failed ? "error" : "done";
    update();
  });

  pi.on("ui_prompt_start", (event) => {
    blocked = event.kind === "confirm" ? "permission" : "question";
    update();
  });

  pi.on("ui_prompt_end", () => {
    blocked = undefined;
    update();
  });

  pi.on("session_shutdown", async () => {
    closed = true;
    if (desired) report("clear");
    await sending;
  });
}
