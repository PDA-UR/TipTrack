# Claude Code usage documentation

This repository is generally developed with AI-assisted engineering: the maintainer designs
the architecture, Claude Code (an AI coding assistant) implements it, often building upon
existing work, and the maintainer reviews the result.
Every significant design decision is made by the maintainer, or together with the maintainer;
Claude Code might propose options but does not decide on its own.

This file logs every noteworthy change Claude Code made that alters behaviour.
Each entry records what changed and why; for larger changes, it also lists the alternatives
that were considered and why they were rejected.
The authorship of the code is also marked in the source:
- `Written by Claude Code` at the top of files written entirely by Claude Code.
- `Written with the help of Claude Code` on functions or lines it added or changed in
  human-written files.

## 2026-12-02: Clamp the camera buffer count to the SDK's minimum (`flir_blackfly_s.py`)

### What changed

`FlirBlackflyS.apply_camera_settings()` sets `StreamBufferCountManual` to
`max(NUM_BUFFERS, minimum the SDK allows)` instead of `NUM_BUFFERS` alone.

### Why / alternatives

Spinnaker 4.4 requires at least 2 stream buffers and rejects `NUM_BUFFERS = 1` with an
`OutOfRangeException`. `__init_multiple_cameras()` catches it and returns before
`BeginAcquisition()`, so no frames arrived and the calibration tool showed no camera preview.
Clamping follows how the same method already treats exposure time, gain and frame rate, and keeps a
single buffer on SDK versions that allow it. With the `NewestOnly` buffer handling mode the extra
buffer adds no latency: the camera still hands over only the newest frame.

- Setting `NUM_BUFFERS = 2`: rejected because it would also change the setup on SDK versions
  that accept a single buffer.

## 2026-09-08: Fix window dragging with the pen as mouse (`hid_device.py`)

### What changed

`hid_device.py` and `TipTrack/utility/mouse_input_generator.py` (commit `0205ec4`). Pen detection
(`TipTrack/pen_events/`) and the camera code are unchanged.

Bugs fixed:
- **Stuck button after lifting the pen.** `PenEventsController.merge_pen_events_new()` returns an
  empty list once the pen has been missing for `TIME_POINT_MISSING_THRESHOLD_MS` (60 ms), and
  `process_events()` read `active_pen_events[0]` from it. The `IndexError` was swallowed by the
  PySpin callback, so the button release was never sent and a dragged window stayed on the cursor.
- **Stuck button at the table edge.** Events outside the projection area were discarded entirely,
  including the release of a drag that ended there.
- **Right click in the middle of a drag.** `is_click_stationary()` read x from the point with the
  largest y, combined the axes with `and` instead of `or` (movement along one axis did not count),
  and returned `True` when the threshold was exceeded. With `LONG_PRESS_EQUALS_RIGHT_CLICK` a
  horizontal drag dropped the window and opened a context menu after 0.35 s.
- **Button bookkeeping out of sync.** One `was_pressed` flag served both buttons, `left_pressed` /
  `right_pressed` were class attributes never reset on release, and `current_click_type` was reset
  before the release used it.
- Smaller: mutable class attributes in `HIDDevice`; the camera started before the mouse generator
  existed; no release on Ctrl+C; `UInputError` printed a hint and continued; `KEY_POWER` and a
  duplicate `BTN_MOUSE` (= `BTN_LEFT`) in the capabilities; an unused `ABS_PRESSURE` axis; a
  meaningless `resolution=31`; axis maximum `w` instead of `w-1`; unused `input_event()` and
  `debug_mode_thread()`.

New behaviour:
- `MouseInputGenerator` keeps the pressed button in one variable, `pressed_button`
  (`None`/`'left'`/`'right'`/`'middle'`), set only through the idempotent `set_button_state()`.
  `move_event()` clamps to the screen and rounds. New `release_all()` and `close()`. The device is
  named `TipTrack Pen` and declares only left/right/middle buttons, the wheel and `ABS_X`/`ABS_Y`.
- `HIDDevice.process_events()` is a state machine per frame: select the pen event that owns the
  press (by `drag_pen_id`, so a second pen cannot take over a drag), then start, update or end the
  press, and send one `sync_event()` at the end. Outside the projection area, events are ignored only
  while no button is pressed; during a press the clamped position is applied so the release lands.
- Right-click promotion: `moved_since_press` latches once the pen moves further than
  `MAX_MOVEMENT_PX` from the touch-down point, and only a press that never moved can become a right
  click.
- Dropouts: the button stays pressed for `PEN_LOST_GRACE_SEC` (0.15 s) after the pen event
  disappears. Within that time the nearest touching pen event within `PEN_REAPPEAR_MAX_DISTANCE_PX`
  (500 px) continues the drag, because the controller gives a re-detected pen a new ID.
- A daemon watchdog releases the button when no frames arrive for `WATCHDOG_TIMEOUT_SEC` (1 s);
  `run()` blocks the main thread so Ctrl+C reaches `shutdown()`, which releases the button and
  closes the device. A lock guards the mouse state shared by the camera callback and the watchdog.
- `MAX_MOVEMENT_PX` raised from 5 to 25: 5 px at 4K is about 1.3 mm on the surface, below the
  detection's jitter. `LONG_PRESS_EQUALS_RIGHT_CLICK` stays `False` by default.

### Why / alternatives

Clicking and drawing worked, but dragging windows did not: windows stayed attached to the cursor,
dropped at the table edge, or opened a context menu mid-drag.

- **The button state is read from `MouseInputGenerator`** rather than mirrored in `HIDDevice`. A
  second copy of the state was the cause of the bookkeeping bug.
- **Clamp coordinates during a press** rather than discarding them: discarding is only safe while no
  button is held. New presses still cannot start outside the projection area, so reflections beyond
  the table click nothing.
- **Right click: press left immediately, promote later.** The alternative, delaying every press by
  `LONG_CLICK_TIME_SEC`, was rejected because it adds 0.35 s to the start of every drag. Accepted
  trade-off: a stationary long press sends a full left click before the right click.
- **Grace period with ID adoption.** A grace period alone would only delay the release, because the
  re-detected pen comes back under a new ID. Accepted trade-off: a real lift releases up to 0.15 s
  late (`PEN_LOST_GRACE_SEC = 0` restores immediate release).
- **No `INPUT_PROP_DIRECT` on the uinput device**: it would make X11/libinput treat the pen as a
  touchscreen, which changes drag and gesture behaviour; the device stays an absolute pointer.
- **Smoothing in `PenEventsController` left as it is** (`SMOOTHING_FACTOR = 0.2`). It makes the
  position lag behind the pen, but the other frontends use it too.
