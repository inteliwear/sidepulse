Status: Implemented

# Codex automatic approval status

Codex emits `PermissionRequest` before automatic approval reviews as well as manual prompts. SidePulse currently renders both as Waiting for Input. Confirmed automatic reviews should remain Working; genuine questions and manual or unknown approvals must retain their current attention state.

## Provenance and scope

Adapt the Codex-only reviewer detection by Cameron Aubert (@caubert) in [upstream PR #58](https://github.com/inteliwear/sidepulse/pull/58), specifically commits `98bf48d433c9d488587da2b01f23e08b8d1caa59` and `62793e2744e156a792977bbb814d1a61b35a6a3c`. Keep the Copilot integration outside this change. This focused alternative also relates to [issue #61](https://github.com/inteliwear/sidepulse/issues/61) and [PR #62](https://github.com/inteliwear/sidepulse/pull/62). It uses reviewer evidence rather than a timer.

Intended files:

- `src/sidepulse/codex_hook.py`: bounded, read-only lookup of the matching session and turn's reviewer metadata, based on #58.
- `src/sidepulse/hook.py`: annotate hook diagnostics at ingestion with reviewer metadata only.
- `src/sidepulse/collector.py`: classify confirmed automatic reviews as work and exclude them from pending human approvals.
- `src/sidepulse/program_adapter.py` and, if necessary, a small generic guard in `program_status.py`: preserve pending questions and manual approvals when automatic-review events reach the current daemon.
- `docs/protocol/program-status.md` and its schema: document reviewer classification and the local blocked-state guard.
- `tests/test_codex_approvals.py`: synthetic regression coverage for legacy and current daemon/forwarded paths.

## Compatibility and validation

Only confirmed automatic reviews for tools that use the turn reviewer change behavior. Unknown or absent metadata, app-specific approvals, and Computer Use approvals remain Waiting for Input. Real questions remain visible, including asynchronous questions while other work continues. Do not infer the effective reviewer from global configuration or use elapsed time as evidence.

Transcript access is local, bounded, and limited to regular files. Unsupported or incomplete data falls back to existing behavior. Do not forward transcript text. All committed examples, fixtures, PR text, and review evidence must be synthetic or public; do not publish personal screenshots, conversation names, logs, or paths.

Verify cancellation without a completion hook, matching session/turn identity, manual and unknown reviewers, concurrent question/manual guards, malformed/truncated/special-file inputs, and forwarding behavior. Run the relevant hook, program-state, question, packaging, and configured full-suite checks in isolated test directories without contacting the installed service. Record platform checks that cannot run locally.

## Non-goals

No Copilot support, approval-policy changes, automatic approval decisions, timer debounce, general subagent permission-accounting changes, live installation, or service restart.

## Outcome

Implemented for [PR #107](https://github.com/inteliwear/sidepulse/pull/107) on 2026-12-04. The adaptation retains Cameron Aubert's reviewer lookup and legacy pending-permission safeguards, adds session-header verification, and integrates it with the current daemon. A local blocked-state guard preserves existing human waits without changing the forwarded protocol fields. The guard's schema and documentation are updated. Copilot and general subagent-permission accounting remain outside the change.

Validation:

- Python 3.10.20: full macOS suite, 1,421 passed, 18 skipped, 793 subtests passed; clean-room installation, required UI checks, and plugin checks included.
- Python 3.12.13: configured full-suite rerun, 1,409 passed, 30 skipped, 655 subtests passed. Clean-room installation passed in the preceding full run and was excluded from the rerun. An initial release-script test used the system's unsupported Python; correcting subprocess PATH resolved it, and all four release-script checks passed.
- Separate menu-bar CPU checks passed on both versions. Idle was 0.06% of one core, Working 0.03%, and Waiting for Input 0.01%, below the configured limits.
- The synthetic replay compares public upstream `main` with daemon accounting and forwarded receiver state: confirmed automatic shell reviews change from Waiting for Input to Working; manual/unknown/app-specific approvals and genuine questions retain Waiting for Input.
- `git diff --check`, JSON schema parsing, and changed-file public-only/credential scans passed. The repository has no configured formatter or type/lint command; its installed Git pre-commit hook only checks whether a pre-commit configuration requires installation.

Skipped checks are native Windows behavior, the Linux-only setup check, and nine optional HTTP bridge checks because `SIDEPULSE_BRIDGE_BINARY` is not configured. Existing Python 3.12 setup tests emit eight `forkpty` deprecation warnings. Current upstream workflows require maintainer approval before jobs run. No physical-LED or new live-Codex smoke test is claimed, and the installed service was not modified or restarted.

## ⚠️ Attention and behavior changes

> [!IMPORTANT]
> 🔵 **BEHAVIOR CHANGE** — Confirmed Codex automatic approval reviews remain Working. Manual prompts, real questions, and unknown reviewer metadata retain Waiting for Input.

> [!WARNING]
> 🟠 **WARNING** — Codex transcript format is not a stable hook interface. If the matching metadata is unavailable or unsupported, SidePulse conservatively retains the existing attention state.

> [!WARNING]
> 🟠 **WARNING** — Upstream CI awaits maintainer approval. Native Windows/Linux and optional HTTP bridge checks were not run locally; the required macOS software checks passed. Physical LED behavior and a new live-Codex smoke test remain unverified. Existing Python 3.12 setup tests emit `forkpty` deprecation warnings.
