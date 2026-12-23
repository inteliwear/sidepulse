Status: In progress

# Preview resume timing

Compact animation previews retain a firmware WASM player while settings,
menus, or the editor are hidden. Resuming after a long gap makes the player
catch up in visible bursts. Neon Lid Open reproduced with an eight-hour
simulated pause flashes about every 83 ms for two seconds before returning
to its 1.15-second period.

## Scope and file claims

- `src/sidepulse/virtual_device.py`: restart only compact preview players
  after a drawing gap longer than one second, including a delayed first draw.
- `tests/test_preview_timing.py`: real AppKit/WASM regression coverage for
  long pauses, uninterrupted playback, and unchanged non-preview behavior.
- `docs/testing/preview-resume-timing/`: synthetic before/after visual evidence
  and a short animation, with source revisions and fixture metadata in the PR.

No firmware, source animation, device timing, persisted settings, dependency
specifications, installed application, or background service changes.

## Overlap assessment

Open upstream PR #88 changes notch rendering but explicitly leaves compact
previews on their current drawing path. Its changes do not replace
`_colors_for_draw`; keep this fix within preview clock handling and verify
patch compatibility before review. PRs #94, #49, and #46 also touch the shared
module for monitor placement or status rendering, outside preview timing.
Use a separate test module to avoid their existing UI-test file claims.

## Implementation and validation

1. Add a failing regression using the actual preview view and packaged WASM
   with simulated eight-hour and day-long pauses.
2. Record the last preview frame/parse timestamp. On a gap over one second,
   reset and reparse the preview at the current timestamp before drawing.
   Keep ordinary frames and the noncompact device path unchanged.
3. Check settings, popup, and editor preview construction; cover delayed first
   draw, same-program refreshes, normal/short-gap playback, and repeat pauses.
4. Capture comparable synthetic before/after frames and motion evidence.
5. Run the relevant AppKit tests and configured validation, inspect secrets
   and the final diff, push, and mark the PR ready when required checks pass.

## Outcome

2026-12-05 — [PR #109](https://github.com/inteliwear/sidepulse/pull/109)
implements the preview-only restart. The 17 real AppKit/WASM tests include
settings, dropdowns, the editor, delayed first draws, eight-hour/day-long
pauses, repeated pauses, uninterrupted/short-gap playback, noncompact device
playback, and fixed battery colors. Twelve regression cases failed before
the change; all 17 pass afterward.

The local suite passed with 1,408 tests and 615 subtests, 30 skips, and eight
existing Python 3.14 `forkpty` deprecation warnings in setup tests. Clean-room
installation tests were omitted because package dependencies are unchanged.
The test environment needs the worktree Python on `PATH` and the existing
signing key selected for disposable Git fixtures; signing stays enabled.
`git diff --check` passes, and PR #88's renderer patch applies cleanly to the
modified module.

Deviation: synthetic light/dark before/after screenshots and six-second
recordings are attached directly to the PR rather than committed under
`docs/testing/`. They render actual AppKit/WASM preview frames with an
eight-hour simulated drawing pause at 60 Hz (recordings encoded at 30 Hz),
640 × 180 pt at 2× scale, on macOS 27.2 arm64 / Python 3.14.6 / PyObjC 13.1.
The baseline is upstream revision `4ebe1a3849c8098b87e7ef9436d9d2f875df8e46`.
No personal application screenshots or logs are included.

Remaining readiness gate: upstream Actions reports `action_required` for
fork-workflow approval. A maintainer must approve the workflows; after checks
pass, mark the PR ready and update this plan to `Implemented`. The installed
application and running services have not been changed.

## ⚠️ Attention and behavior changes

> [!IMPORTANT]
> 🔵 BEHAVIOR CHANGE — Compact previews restart after a drawing pause longer
> than one second rather than replaying hidden time. Continuous playback
> keeps its existing timing.

> [!IMPORTANT]
> 🟣 VISUAL QA — Review the simulated hidden-time recording. Evidence uses
> deterministic elapsed-time jumps in real AppKit/WASM views, not an actual
> eight-hour wait or personal application screenshots.

> [!WARNING]
> 🟠 WARNING — Upstream CI has not run because fork workflows await maintainer
> approval. Local validation is green; the PR remains draft until CI passes.
