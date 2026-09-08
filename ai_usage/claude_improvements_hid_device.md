# Improvements to `hid_device.py` and `mouse_input_generator.py`

This document describes the changes made to the TipTrack HID device (pen → mouse input) and the
reasoning behind them. It was written by Claude Opus 5 alongside the code changes.

**Motivation:** clicking and drawing worked, but *dragging windows around* misbehaved — windows would
stay glued to the cursor, get dropped at the screen edge, or suddenly open a context menu mid-drag.

**Scope:** only `hid_device.py` and `TipTrack/utility/mouse_input_generator.py` were modified.
Nothing in the pen detection (`TipTrack/pen_events/`) or the camera code (`TipTrack/cameras/`) was
touched. All line numbers referring to "the old code" are relative to commit `1ad8d31`.

---

## 1. Defects that were found

### 1.1 `active_pen_events[0]` on an empty list — the main drag bug

Old `hid_device.py:78`:

```python
active_pen_event = active_pen_events[0]
```

`PenEventsController.merge_pen_events_new()` returns an **empty** list as soon as the pen has been
missing for `TIME_POINT_MISSING_THRESHOLD_MS` (60 ms, `pen_events_controller.py:17`). That is exactly
what happens when the pen is lifted off the surface at the end of a drag.

`process_events()` then raised `IndexError` **before** reaching any mouse code, so the button release
was never sent and the dragged window stayed attached to the cursor. The exception did not kill the
program because it is raised inside the PySpin device-event callback (`flir_blackfly_s.py:93`), which
swallows it — the frame was simply discarded.

This was the primary cause of the reported dragging problems.

### 1.2 Out-of-bounds pen events skipped everything

Old `hid_device.py:125`:

```python
if 0 <= x <= WINDOW_WIDTH and 0 <= y <= WINDOW_HEIGHT:
    ...  # move, click and release all happened inside this block
```

Dragging a window towards a table edge moves the pen outside the projection area. Lifting it there
discarded the release as well — a second way to get a stuck button.

### 1.3 `is_click_stationary()` was wrong in three ways

Old `hid_device.py:145`:

```python
max_x = max(self.last_draw_coords, key=lambda t: t[1])[0]   # sorts by y, reads x
...
if (max_x - min_x) > MAX_MOVEMENT_PX and (max_y - min_y) > MAX_MOVEMENT_PX:
    return True
```

* `max_x` sorted by **y** and then read **x** — a copy/paste error.
* `and` should have been `or`: movement along a single axis did not count as movement at all.
* The function returned `True` when the movement threshold was *exceeded*, while its name and the
  caller's log message (`'Stationary click/draw detected'`) claimed the opposite.

Consequence with `LONG_PRESS_EQUALS_RIGHT_CLICK = True`: a horizontal window drag was still
considered "stationary", so after 0.35 s the code released the left button and pressed the right one
in the middle of the drag — dropping the window and opening a context menu. This is what the old
comment "This still causes dragging to be somewhat buggy" referred to.

### 1.4 Button bookkeeping in `MouseInputGenerator` could desync

* A single `was_pressed` flag was shared between the left and the right button.
* `left_pressed` / `right_pressed` were **class** attributes (shared state, not per instance) and were
  never reset on the normal release path — old line 84 cleared `was_pressed` but left
  `left_pressed = True` forever.
* `hid_device.py:94` reset `current_click_type` to `'left'` *before* it was used at line 134, so the
  release of a right-button drag went through the left-button branch and only worked by accident.

### 1.5 Smaller issues fixed along the way

| Issue | Why it mattered |
| --- | --- |
| `HIDDevice` kept mutable state (`last_draw_coords = []`) as **class** attributes | Shared between all instances; a classic Python pitfall. |
| `FlirBlackflyS(subscriber=self)` was created *before* `self.mouse_input_generator` | A camera frame arriving during construction would raise `AttributeError`. |
| No cleanup path | Ctrl+C during a drag left the mouse button pressed and the uinput device open. |
| `except UInputError:` printed a hint and then continued | `self.device` stayed undefined, so the real failure surfaced later as a confusing `AttributeError`. |
| `e.KEY_POWER` and `e.BTN_MOUSE` in the capabilities | `BTN_MOUSE == BTN_LEFT` (verified), so it was a duplicate; a virtual device that claims a power key is a bad idea. |
| `ABS_PRESSURE` axis declared but never written | Advertised a pressure axis that was always 0. |
| `resolution=31` on the absolute axes | `resolution` means "units per mm" and was meaningless here. |
| `AbsInfo(max=w)` while coordinates run `0 .. w-1` | Slight scaling offset; the pointer could never reach the last pixel column/row. |
| Dead code: `input_event()`, `debug_mode_thread()` | `input_event()` was unused and contained a 10 ms `sleep`. |

---

## 2. New design

### 2.1 `TipTrack/utility/mouse_input_generator.py` — one source of truth

`hid_device.py` is the only caller (verified by grep), so the API was free to change.

The three boolean flags are replaced by a single variable `self.pressed_button`
(`None | 'left' | 'right' | 'middle'`) and an **idempotent** setter:

```python
def set_button_state(self, button):
    if button == self.pressed_button:
        return
    if self.pressed_button is not None:
        self.device.write(e.EV_KEY, BUTTON_CODES[self.pressed_button], 0)
    if button is not None:
        self.device.write(e.EV_KEY, BUTTON_CODES[button], 1)
    self.pressed_button = button
```

Because it compares against the state it just wrote, the virtual device and our bookkeeping cannot
drift apart. Switching directly from left to right releases the old button and presses the new one
within the same event packet.

Other changes:

* `move_event(x, y)` clamps to `[0, w-1] × [0, h-1]` and rounds (the caller previously truncated with
  `int()` and did not clamp at all).
* `release_all()` — release + `syn()`; used by the watchdog and on shutdown.
* `close()` — `release_all()` then closes the device.
* `__init__` re-raises after printing the `chmod /dev/uinput` hint.
* Capabilities reduced to `BTN_LEFT / BTN_RIGHT / BTN_MIDDLE`, `REL_WHEEL` and `ABS_X / ABS_Y`.
* The device is now named `TipTrack Pen` instead of `mouse`, which makes it easy to find in
  `xinput list` / `evtest`.
* Removed: `input_event()`, `click_event()`, `was_pressed`, `left_pressed`, `right_pressed`.

### 2.2 `hid_device.py` — an explicit pointer state machine

All state is now per instance and created in `__init__`:

| Attribute | Purpose |
| --- | --- |
| `drag_pen_id` | ID of the pen event that owns the current press |
| `press_timestamp`, `press_origin` | When and where the pen touched down |
| `moved_since_press` | Latches once the pen travelled further than `MAX_MOVEMENT_PX` |
| `pen_lost_timestamp` | When the tracked pen event disappeared while a button was held |
| `last_position` | Last position of the tracked pen event |
| `last_frame_timestamp` | Used by the watchdog |

The pressed button itself is **not** mirrored here — it is read from
`self.mouse_input_generator.pressed_button` so that there is exactly one source of truth.

`process_events()` per frame:

1. Record `last_frame_timestamp` (watchdog input).
2. `__select_pen_event()` picks the pen event that controls the cursor.
3. If there is none → `__handle_pen_lost()`, then try to select once more (a different pen event
   present in the same frame can start a new press immediately instead of one frame later).
4. Classify the event: `is_touching = state == PenState.DRAG`, `is_inside = 0 <= x < WINDOW_WIDTH …`.
5. Events outside the projection area are ignored **only while no button is pressed**. While a button
   is held, the (clamped) position is always applied so the release always lands. *(Fix for 1.2.)*
6. Transitions: touching + nothing pressed → `__start_press()`; touching + pressed →
   `__update_press()`; not touching + pressed → `__end_press()`.
7. A single `sync_event()` at the end, so the position update and the button change reach the OS
   within the same event packet.

`__select_pen_event()` looks up the event whose `id == drag_pen_id` while a drag is running, so a
second pen appearing on the surface cannot take over the drag. When the list is empty it returns
`None` instead of raising. *(Fix for 1.1.)*

`__update_press()` replaces `is_click_stationary()` and the `last_draw_coords` list entirely — no
per-frame coordinate list and no min/max scan, just one `math.hypot()` against `press_origin`. Once
`moved_since_press` latches, the press stays a left-button press for the rest of the stroke, so the
button can never change in the middle of a drag. *(Fix for 1.3.)*

### 2.3 Surviving short detection dropouts

`PEN_LOST_GRACE_SEC` (150 ms) keeps the button pressed after the tracked pen event disappears.

The subtlety: `PenEventsController` deletes a pen event after 60 ms of absence and the re-detected
pen comes back as a **new pen event with a new ID**. A grace period alone would therefore only have
*delayed* the release by 150 ms without preserving the drag. `__find_reappeared_pen_event()` closes
that gap — within the grace period it adopts the closest touching pen event that is within
`PEN_REAPPEAR_MAX_DISTANCE_PX` (500 px) of the last known position and continues the drag with it.

Beyond the grace period the button is released at the last known position.

### 2.4 Watchdog and shutdown

`debug_mode_thread()` (which only existed to keep the process alive) is replaced by:

* `run()` — blocks the main thread, so `KeyboardInterrupt` arrives where it can be handled.
* `__watchdog_thread()` — a **daemon** thread that releases the button if no frames arrived for
  `WATCHDOG_TIMEOUT_SEC` (1 s) while a button is pressed. This is the last-resort guard against a
  stalled camera or an exception somewhere upstream.
* `shutdown()` — releases the button and closes the uinput device; called from a `finally:` block.

Both the camera callback thread and the watchdog thread touch the device, so all mouse state changes
are guarded by `self.lock`.

---

## 3. Design decisions and trade-offs

**Clamp coordinates instead of discarding them.** Discarding out-of-bounds events is only safe while
no button is pressed. While dragging, the position must keep tracking to the screen edge, otherwise
the release event is lost. New presses still cannot be started from outside the projection area, so
stray reflections outside the table cannot click anything.

**Track the pen by ID, not by list position.** `active_pen_events[0]` means "whatever pen event
happens to be first". Locking onto `drag_pen_id` means a second pen (or a reflection) appearing on
the table cannot hijack a running drag.

**Read the button state from the generator.** Mirroring it in `HIDDevice` would create a second
source of truth that can desync — which is precisely defect 1.4. `set_button_state()` being
idempotent means `HIDDevice` can call it every frame without thinking about the current state.

**Right-click promotion is gated on "never moved", not "not moving right now".** The old code
re-evaluated movement over a sliding list of coordinates. A drag that paused for 0.35 s could
therefore be promoted to a right click. `moved_since_press` latches permanently for the stroke, so
promotion is only ever possible for a press that never moved at all.

**`LONG_PRESS_EQUALS_RIGHT_CLICK` stays `False` by default.** The feature is repaired but not enabled,
matching the previous default. Note the inherent trade-off of the "press left immediately, promote
later" approach: a stationary long press sends a complete left click *before* the right click. The
alternative — delaying every press by `LONG_CLICK_TIME_SEC` — would add 350 ms of latency to the start
of every drag, which is far worse for window dragging.

**`MAX_MOVEMENT_PX` raised from 5 to 25.** 5 px at 4K is roughly 1.3 mm on the surface, which is below
the jitter floor of the pen detection. Tune this on the actual table if right clicks feel too easy or
too hard to trigger.

**Grace period rather than immediate release.** A pen briefly lost mid-drag should not drop the
window. The cost is that a genuine lift releases the button up to 150 ms late. Set
`PEN_LOST_GRACE_SEC = 0` to get immediate releases back.

**No `INPUT_PROP_DIRECT` on the uinput device.** Setting it would make X11/libinput classify the
device as a *touchscreen* rather than an absolute pointer, which changes drag and gesture semantics
considerably. The device deliberately stays an absolute-positioning mouse, as before.

**Upstream code was left alone.** The smoothing in `PenEventsController` (`SMOOTHING_FACTOR = 0.2`)
makes the reported position lag noticeably behind the pen, which affects exactly where a window is
grabbed. Reducing that lag would improve the feel of dragging, but it lives in
`pen_events_controller.py` and is used by the other frontends too, so it was out of scope here.

---

## 4. Tunable constants (top of `hid_device.py`)

| Constant | Default | Meaning |
| --- | --- | --- |
| `LONG_PRESS_EQUALS_RIGHT_CLICK` | `False` | Enable the long-press → right-click gesture |
| `MAX_MOVEMENT_PX` | `25` | Movement that turns a press into a drag (disables right-click promotion) |
| `LONG_CLICK_TIME_SEC` | `0.35` | How long a stationary press must be held to become a right click |
| `PEN_LOST_GRACE_SEC` | `0.15` | How long the button stays pressed after the pen event disappears |
| `PEN_REAPPEAR_MAX_DISTANCE_PX` | `500` | How far away a re-detected pen may be to continue a drag |
| `WATCHDOG_TIMEOUT_SEC` | `1.0` | Force-release the button if no frames arrive at all |

---

## 5. Verification

**Automated (no hardware needed).** A test script drives `HIDDevice.process_events()` with synthetic
pen events while the cameras, the pen detection and the uinput device are replaced by stubs, so it
emits no real mouse events on the desktop. All 17 checks pass:

* lifting the pen (empty event list) releases the button; the button is still held during the grace period
* a drag that leaves the projection area is clamped and still releases
* hover outside the projection area does not move the cursor
* a hover event after a drag releases the button
* a second pen does not hijack a running drag
* a drag survives a dropout that gives the pen a new ID; a far away pen does not continue the drag;
  a reappearance after the grace period starts a new press
* no right click while the flag is off; a stationary long press becomes a right click while it is on
* a purely horizontal *and* a purely vertical drag are never promoted to a right click (the old bug)
* the watchdog releases when frames stop; `shutdown()` releases a held button

The script lives outside the repository (session scratchpad,
`test_hid_state_machine.py`); copy it into the repo if it should be kept.

**Device check.** `MouseInputGenerator` was instantiated for real and the resulting device verified in
`/proc/bus/input/devices` (name `TipTrack Pen`, `EV_ABS` with `ABS_X`/`ABS_Y`, three buttons, no
`KEY_POWER`) without emitting any events.

**On the actual table** (not yet done — needs the projector and cameras):

1. `sudo chmod +0666 /dev/uinput`, then `python hid_device.py`.
2. Drag a window across the full surface, including past the projection edge, and release — the
   window must drop where the pen lifts.
3. Lift the pen abruptly in the middle of a drag — the window must be released, not stuck.
4. Tap for single clicks; check that no clicks are missing or doubled.
5. Press Ctrl+C during a drag — the mouse button must not stay pressed afterwards.
6. Optionally set `LONG_PRESS_EQUALS_RIGHT_CLICK = True` and verify that a stationary 0.35 s press
   opens a context menu while a drag never does.

---

## 6. Known limitations / possible follow-ups

* **Still single-pen.** `__select_pen_event()` falls back to the oldest pen event
  (`active_pen_events[0]`, the list is sorted by ID in `ir_pen.py:118`). Supporting several pens needs
  more than one pointer device — see the `TODO` in the code.
* **`evdev` is missing from `pyproject.toml`** although it is required by
  `mouse_input_generator.py`. A bare `uv sync` would remove it (as it would remove PySpin). Consider
  adding it to the dependency list.
* **Position lag from upstream smoothing** — see the last design decision in section 3.
* **The pen-detection dropout window is fixed upstream** at `TIME_POINT_MISSING_THRESHOLD_MS = 60`.
  If drags still break on dropouts, raising that value is more effective than raising
  `PEN_LOST_GRACE_SEC`, because it keeps the pen event ID stable.
