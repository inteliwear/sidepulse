"""Compact previews resume in real time, using real AppKit and firmware WASM."""

from __future__ import annotations

import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("animation previews require macOS", allow_module_level=True)

from AppKit import NSApplication

from sidepulse import status_bar as sb
from sidepulse import virtual_device as vd
from sidepulse.led_status import builtin_animation_program
from sidepulse.settings import AgentMonitorSettings


START_MS = 1_000_000_000
NEON_LID_OPEN = builtin_animation_program("neon-lid-open", 8)


@pytest.fixture(scope="module", autouse=True)
def app():
    # Never run the event loop or show a window.
    return NSApplication.sharedApplication()


@pytest.fixture
def clock(monkeypatch):
    now = [START_MS]
    monkeypatch.setattr(vd, "monotonic_ms", lambda: now[0])
    return now


def preview(program=NEON_LID_OPEN, *, compact=True):
    view = vd.VirtualLedView.alloc().initWithFrame_(((0, 0), (90, 28)))
    view.setCompactPreview_(compact)
    view.setProgram_(program)
    assert view.wasm_controller is not None
    assert view.wasm_error is None
    return view


@pytest.mark.parametrize("pause_ms", [8 * 60 * 60 * 1000, 24 * 60 * 60 * 1000])
@pytest.mark.parametrize("draw_before_pause", [False, True])
@pytest.mark.parametrize("program", [NEON_LID_OPEN, builtin_animation_program("lid-closed", 8)])
def test_preview_resumes_like_a_fresh_player(clock, pause_ms, draw_before_pause, program):
    resumed = preview(program)
    if draw_before_pause:
        resumed._colors_for_draw()
    clock[0] += pause_ms
    # Settings refreshes the same source program when reopened.
    resumed.setProgram_(program)
    fresh = preview(program)
    resumed_at = clock[0]
    for frame in range(240):
        clock[0] = resumed_at + round(frame * 1000 / 60)
        assert resumed._colors_for_draw() == fresh._colors_for_draw(), frame
    assert resumed.current_program == program
    assert resumed.rendered_program == vd.compact_preview_program(program)
    assert resumed.wasm_error is None


@pytest.mark.parametrize("surface", ["settings", "dropdown", "editor"])
def test_actual_preview_surfaces_resume_without_catch_up(clock, monkeypatch, tmp_path, surface):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))
    monkeypatch.setattr(sb, "load_settings", AgentMonitorSettings)
    controller = sb.StatusBarController.alloc().init()
    window = None
    if surface == "settings":
        window = sb.build_settings_window(controller)
        view = controller.settings_fields["agent_animation_preview_lid_open"]
    elif surface == "dropdown":
        row = sb.AgentAnimationMenuItemView.alloc().initWithFrame_(((0, 0), (204, 32)))
        row.configurePopup_mode_animation_label_program_(
            None, "lid_open", "neon-lid-open", "Neon Lid Open", NEON_LID_OPEN,
        )
        row.viewWillDraw()
        view = row.animation_preview
    else:
        window = sb.build_agent_animation_editor_window(controller)
        view = controller.agent_animation_editor_preview
    try:
        assert view.compact_preview
        view.setProgram_(NEON_LID_OPEN)
        view._colors_for_draw()
        clock[0] += 8 * 60 * 60 * 1000
        fresh = preview()
        for elapsed in (0, 17, 100, 133, 300, 600, 900):
            clock[0] = START_MS + 8 * 60 * 60 * 1000 + elapsed
            assert view._colors_for_draw() == fresh._colors_for_draw()
    finally:
        if window is not None:
            window.orderOut_(None)
        controller.antigravity_open_queue.shutdown(wait=True)


def test_continuous_playback_and_same_program_refresh_keep_their_phase(clock):
    view = preview()
    reference = vd.SdLedWasmController(vd.LED_COUNT)
    reference.parse(view.rendered_program, clock[0])
    for elapsed in range(0, 4000, 17):
        clock[0] = START_MS + elapsed
        view.setProgram_(NEON_LID_OPEN)
        actual = view._colors_for_draw()
        expected = reference.step(clock[0])
        assert [tuple(round(c * 255) for c in pixel[:3]) for pixel in actual] == expected


@pytest.mark.parametrize("gap_ms", [500, 1000])
def test_short_draw_gaps_preserve_the_preview_phase(clock, gap_ms):
    view = preview()
    reference = vd.SdLedWasmController(vd.LED_COUNT)
    reference.parse(view.rendered_program, clock[0])
    for elapsed in (0, 150, 150 + gap_ms, 167 + gap_ms):
        clock[0] = START_MS + elapsed
        actual = view._colors_for_draw()
        expected = reference.step(clock[0])
        assert [tuple(round(c * 255) for c in pixel[:3]) for pixel in actual] == expected


def test_repeated_pauses_restart_each_time(clock):
    view = preview()
    for _ in range(3):
        view._colors_for_draw()
        clock[0] += 8 * 60 * 60 * 1000
        fresh = preview()
        assert view._colors_for_draw() == fresh._colors_for_draw()
        clock[0] += 180
        assert view._colors_for_draw() == fresh._colors_for_draw()


def test_noncompact_device_playback_keeps_elapsed_time(clock):
    view = preview(compact=False)
    reference = vd.SdLedWasmController(vd.LED_COUNT)
    reference.parse(NEON_LID_OPEN, clock[0])
    for elapsed in (0, 180, 8 * 60 * 60 * 1000, 8 * 60 * 60 * 1000 + 17):
        clock[0] = START_MS + elapsed
        actual = view._colors_for_draw()
        expected = reference.step(clock[0])
        assert [tuple(round(c * 255) for c in pixel[:3]) for pixel in actual] == expected


def test_fixed_battery_colors_are_not_restarted(clock):
    view = preview()
    view.setBatteryPercent_brightness_(75, 128)
    expected = view._colors_for_draw()
    clock[0] += 24 * 60 * 60 * 1000
    assert view._colors_for_draw() == expected
