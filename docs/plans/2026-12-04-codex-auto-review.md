Status: Draft

# Codex automatic approval status

Codex emits `PermissionRequest` before automatic approval reviews as well as manual prompts. SidePulse currently renders both as Waiting for Input. Confirmed automatic reviews should remain Working; genuine questions and manual or unknown approvals must retain their current attention state.

## Provenance and scope

Adapt the Codex-only reviewer detection by Cameron Aubert (@caubert) in [upstream PR #58](https://github.com/inteliwear/sidepulse/pull/58), specifically commits `98bf48d433c9d488587da2b01f23e08b8d1caa59` and `62793e2744e156a792977bbb814d1a61b35a6a3c`. Keep the Copilot integration outside this change. This focused alternative also relates to [issue #61](https://github.com/inteliwear/sidepulse/issues/61) and [PR #62](https://github.com/inteliwear/sidepulse/pull/62). It uses reviewer evidence rather than a timer.

Intended files:

- `src/sidepulse/codex_hook.py`: bounded, read-only lookup of the matching session and turn's reviewer metadata, based on #58.
- `src/sidepulse/hook.py`: annotate hook diagnostics at ingestion with reviewer metadata only.
- `src/sidepulse/collector.py`: classify confirmed automatic reviews as work and exclude them from pending human approvals.
- `src/sidepulse/program_adapter.py` and, if necessary, a small generic guard in `program_status.py`: preserve pending questions and manual approvals when automatic-review events reach the current daemon.
- `tests/test_codex_approvals.py`: synthetic regression coverage for legacy and current daemon/forwarded paths.

## Compatibility and validation

Only confirmed automatic reviews for tools that use the turn reviewer change behavior. Unknown or absent metadata, app-specific approvals, and Computer Use approvals remain Waiting for Input. Real questions remain visible, including asynchronous questions while other work continues. Do not infer the effective reviewer from global configuration or use elapsed time as evidence.

Transcript access is local, bounded, and limited to regular files. Unsupported or incomplete data falls back to existing behavior. Do not forward transcript text. All committed examples, fixtures, PR text, and review evidence must be synthetic or public; do not publish personal screenshots, conversation names, logs, or paths.

Verify cancellation without a completion hook, matching session/turn identity, manual and unknown reviewers, concurrent question/manual guards, malformed/truncated/special-file inputs, and forwarding behavior. Run the relevant hook, program-state, question, packaging, and configured full-suite checks in isolated test directories without contacting the installed service. Record platform checks that cannot run locally.

## Non-goals

No Copilot support, approval-policy changes, automatic approval decisions, timer debounce, general subagent permission-accounting changes, live installation, or service restart.

## ⚠️ Attention and behavior changes

> [!IMPORTANT]
> 🔵 **BEHAVIOR CHANGE** — Confirmed Codex automatic approval reviews remain Working. Manual prompts, real questions, and unknown reviewer metadata retain Waiting for Input.

> [!WARNING]
> 🟠 **WARNING** — Codex transcript format is not a stable hook interface. If the matching metadata is unavailable or unsupported, SidePulse conservatively retains the existing attention state.
