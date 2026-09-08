
""" TipTrack HID Device

    This script will allow you to use a TipTrack Pen as a Human Interface Device.

    Briefly touch the surface -> Left click
    Touch the surface and hold -> Right click (only if flag LONG_PRESS_EQUALS_RIGHT_CLICK is set to True)

    It currently only works with one Pen (you also only have one mouse cursor)!

    If you get the error message "evdev.uinput.UInputError: "/dev/uinput" cannot be opened for writing"
    -> Run this command first in your terminal (Linux)

    sudo chmod +0666 /dev/uinput

"""

# Transparency on AI usage: Claude Code has been used to identify and fix bugs in this file. All changes are documented
#  in claude_improvements_hid_device.py for full transparency.

import math
import time
import threading
from TipTrack.pen_events.pen_state import PenState
from TipTrack.pen_events.ir_pen import IRPen
from TipTrack.cameras.flir_blackfly_s import FlirBlackflyS
from TipTrack.utility.mouse_input_generator import MouseInputGenerator
import Constants

# Set this flag to True to treat long presses that do not move as right clicks.
LONG_PRESS_EQUALS_RIGHT_CLICK = False

WINDOW_WIDTH = Constants.OUTPUT_WINDOW_WIDTH
WINDOW_HEIGHT = Constants.OUTPUT_WINDOW_HEIGHT

# Distance in px the pen may travel away from the position where it touched down before the press counts as a drag
# instead of a click. This needs to be larger than the jitter of the pen detection. The value is in the output
# resolution, so 25 px are roughly 1.3 cm on a 4K surface.
MAX_MOVEMENT_PX = 25

# Time the pen has to stay down (and stationary) until the press is turned into a right click
LONG_CLICK_TIME_SEC = 0.35

# The pen detection can lose the pen for a few frames. Keep the mouse button pressed for this amount of time after the
# pen event disappeared so that a short dropout does not interrupt a drag.
PEN_LOST_GRACE_SEC = 0.15

# A pen that was missing for longer than TIME_POINT_MISSING_THRESHOLD_MS (see PenEventsController) gets a new pen
# event with a new ID once it is detected again. If that happens within PEN_LOST_GRACE_SEC and not further away than
# this distance from the last known position, we continue the running drag with the new pen event instead of
# dropping whatever the user was dragging.
PEN_REAPPEAR_MAX_DISTANCE_PX = 500

# Last resort: If no camera frames arrive at all while a mouse button is pressed, release it after this amount of
# time. Without this, a stalled or crashed camera would leave the mouse button pressed forever.
WATCHDOG_TIMEOUT_SEC = 1.0
WATCHDOG_INTERVAL_SEC = 0.05


class HIDDevice:
    """ HIDDevice

        Translates the pen events into mouse events.

        All mouse state changes happen either in process_events(), which is called from the camera thread, or in the
        watchdog thread. Both are therefore guarded by a lock.
    """

    def __init__(self):
        self.lock = threading.Lock()

        # ID of the pen event that currently presses the mouse button. It is used to make sure that a second pen
        # appearing on the surface cannot take over a running drag.
        self.drag_pen_id = None

        self.press_timestamp = 0  # Time when the pen touched the surface
        self.press_origin = (0, 0)  # Position where the pen touched the surface
        self.moved_since_press = False  # True as soon as the pen moved further than MAX_MOVEMENT_PX

        self.pen_lost_timestamp = None  # Time when the tracked pen event disappeared while the button was pressed
        self.last_position = (0, 0)  # Last position of the tracked pen event
        self.last_frame_timestamp = time.time()  # Time when we received the last frames from the camera(s)

        self.ir_pen = IRPen()
        self.mouse_input_generator = MouseInputGenerator(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.flir_blackfly_s = FlirBlackflyS(subscriber=self)

        watchdog_thread = threading.Thread(target=self.__watchdog_thread, daemon=True)
        watchdog_thread.start()

    def run(self):
        """ Keep the main thread alive.

        This is needed because the frames from the cameras are received in a separate thread.
        """
        while True:
            time.sleep(0.5)

    def shutdown(self):
        """ Release the mouse button and close the virtual input device.

        Without this, quitting the script during a drag would leave the mouse button pressed.
        """
        with self.lock:
            self.mouse_input_generator.close()

    def on_new_frame_group(self, frames, camera_serial_numbers, matrices):
        """ When new frames are available from the camera(s).

        This method will be called automatically every time new frames are available from the camera(s) used
        for detecting the pen events on the surface.

        """
        if len(frames) > 0: # If frames are available, use them to detect pen events
            active_pen_events, stored_lines, pen_events_to_remove = self.ir_pen.get_ir_pen_events(frames, matrices)

            # Now that we have pen events, we can process them further to generate mouse events
            self.process_events(active_pen_events)

    def process_events(self, active_pen_events):
        """ Turn the current list of pen events into mouse events.

        Note that this method is also called with an empty list. This happens whenever no pen is present on the
        surface, for example after lifting the pen at the end of a drag. It is important to handle this case,
        because otherwise the mouse button would never be released.
        """
        with self.lock:
            now = time.time()
            self.last_frame_timestamp = now

            active_pen_event = self.__select_pen_event(active_pen_events, now)

            if active_pen_event is None:
                # No (matching) pen event present -> The pen was lifted or the detection lost it
                self.__handle_pen_lost(now)

                # If this ended a drag, another pen event present in this frame can start a new press right away
                active_pen_event = self.__select_pen_event(active_pen_events, now)

                if active_pen_event is None:
                    return

            self.pen_lost_timestamp = None

            x = active_pen_event.x
            y = active_pen_event.y
            self.last_position = (x, y)

            # Check if the event happens within the projection area
            is_inside = 0 <= x < WINDOW_WIDTH and 0 <= y < WINDOW_HEIGHT
            is_touching = active_pen_event.state == PenState.DRAG

            button_pressed = self.mouse_input_generator.pressed_button

            # Ignore events outside of the projection area, but only as long as no button is pressed. Otherwise, the
            # release of a drag that left the projection area would get lost.
            if not is_inside and button_pressed is None:
                return

            # Move the mouse to the new position. Coordinates are clamped to the screen.
            self.mouse_input_generator.move_event(x, y)

            if is_touching and button_pressed is None:
                self.__start_press(active_pen_event, now, x, y)
            elif is_touching:
                self.__update_press(now, x, y)
            elif button_pressed is not None:
                self.__end_press()

            # Send the queued position update and the (possible) button change within the same event packet
            self.mouse_input_generator.sync_event()

    def __select_pen_event(self, active_pen_events, now):
        """ Pick the pen event that controls the mouse cursor.

        While a button is pressed, we stay with the pen event that started the press so that a second pen appearing
        on the surface cannot take over the drag. Returns None if there is no usable pen event.
        """
        if self.drag_pen_id is not None:
            for active_pen_event in active_pen_events:
                if active_pen_event.id == self.drag_pen_id:
                    return active_pen_event

            # The pen event that started the drag is gone. It might have been detected again as a new pen event
            # after a short dropout, so look for a replacement close to the last known position.
            return self.__find_reappeared_pen_event(active_pen_events, now)

        if len(active_pen_events) == 0:
            return None

        # TODO: Deal with multiple pens. The list is sorted by ID, so we use the oldest pen event here.
        return active_pen_events[0]

    def __find_reappeared_pen_event(self, active_pen_events, now):
        """ Look for a pen event that continues the drag of a pen event that was lost a moment ago.

        Only used while the mouse button is pressed and only within PEN_LOST_GRACE_SEC after the pen was lost.
        """
        if self.mouse_input_generator.pressed_button is None:
            return None

        if self.pen_lost_timestamp is not None and now - self.pen_lost_timestamp >= PEN_LOST_GRACE_SEC:
            return None

        closest_pen_event = None
        shortest_distance = PEN_REAPPEAR_MAX_DISTANCE_PX

        for active_pen_event in active_pen_events:
            if active_pen_event.state != PenState.DRAG:
                continue

            distance_to_last_position = math.hypot(active_pen_event.x - self.last_position[0],
                                                   active_pen_event.y - self.last_position[1])

            if distance_to_last_position <= shortest_distance:
                shortest_distance = distance_to_last_position
                closest_pen_event = active_pen_event

        if closest_pen_event is not None:
            # Continue the drag with the new pen event
            self.drag_pen_id = closest_pen_event.id

        return closest_pen_event

    def __handle_pen_lost(self, now):
        """ Called when the pen event that we track is no longer present """
        if self.mouse_input_generator.pressed_button is None:
            self.__reset_press_state()
            return

        if self.pen_lost_timestamp is None:
            # Start the grace period. The pen might just be missing for a few frames.
            self.pen_lost_timestamp = now
        elif now - self.pen_lost_timestamp >= PEN_LOST_GRACE_SEC:
            # The pen is really gone -> Release the button at the last known position
            self.__end_press()
            self.mouse_input_generator.sync_event()

    def __start_press(self, active_pen_event, now, x, y):
        """ The pen touched the surface -> Press the left mouse button """
        self.drag_pen_id = active_pen_event.id
        self.press_timestamp = now
        self.press_origin = (x, y)
        self.moved_since_press = False

        self.mouse_input_generator.set_button_state('left')

    def __update_press(self, now, x, y):
        """ The pen is still touching the surface.

        Check if the press should be turned into a right click. This can only happen if the pen has not moved since
        it touched down. As soon as the pen moved once, the press stays a left button press for the rest of the
        stroke. Otherwise the button would change in the middle of a drag.
        """
        if not LONG_PRESS_EQUALS_RIGHT_CLICK or self.moved_since_press:
            return

        if self.mouse_input_generator.pressed_button != 'left':
            return

        distance_to_origin = math.hypot(x - self.press_origin[0], y - self.press_origin[1])

        if distance_to_origin > MAX_MOVEMENT_PX:
            # This is a drag and no longer a click
            self.moved_since_press = True
        elif now - self.press_timestamp >= LONG_CLICK_TIME_SEC:
            # Long press without movement -> Release the left button and press the right one instead
            self.mouse_input_generator.set_button_state('right')

    def __end_press(self):
        """ The pen left the surface -> Release the mouse button """
        self.mouse_input_generator.set_button_state(None)
        self.__reset_press_state()

    def __reset_press_state(self):
        self.drag_pen_id = None
        self.moved_since_press = False
        self.pen_lost_timestamp = None

    def __watchdog_thread(self):
        """ Release the mouse button if the camera(s) stopped sending frames while a button is pressed """
        while True:
            time.sleep(WATCHDOG_INTERVAL_SEC)

            with self.lock:
                if self.mouse_input_generator.pressed_button is None:
                    continue

                if time.time() - self.last_frame_timestamp > WATCHDOG_TIMEOUT_SEC:
                    print('[HIDDevice]: No new frames for {} s while a mouse button was pressed '
                          '-> Releasing it'.format(WATCHDOG_TIMEOUT_SEC))
                    self.mouse_input_generator.release_all()
                    self.__reset_press_state()


if __name__ == '__main__':
    hid_device = HIDDevice()
    try:
        hid_device.run()
    except KeyboardInterrupt:
        pass
    finally:
        hid_device.shutdown()
