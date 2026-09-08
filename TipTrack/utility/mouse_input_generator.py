

# Transparency on AI usage: Claude Code has been used to identify and fix bugs in this file. All changes are documented
#  in claude_improvements_hid_device.py for full transparency.

# The UInput package is used to create a virtual input device
from evdev import UInput, ecodes as e, AbsInfo, UInputError

# Names used by the caller mapped to the evdev button codes
BUTTON_CODES = {
    'left': e.BTN_LEFT,
    'right': e.BTN_RIGHT,
    'middle': e.BTN_MIDDLE
}


class MouseInputGenerator:
    """ MouseInputGenerator

        A virtual absolute-positioning mouse backed by "/dev/uinput".

        The button state is tracked in a single variable (self.pressed_button). All button changes go through
        set_button_state(), which is idempotent: it only writes an event if the requested state differs from the
        current one. This makes it impossible for the virtual device and our bookkeeping to get out of sync, which
        previously caused buttons to remain pressed.

        Note that all write() calls only queue events. They are sent to the OS once sync_event() is called. Position
        updates and button changes should therefore be written before a single sync_event() call so that they reach
        the OS within the same event packet.
    """

    def __init__(self, window_width, window_height):
        self.window_width = window_width
        self.window_height = window_height

        # Currently pressed button: None or one of the keys of BUTTON_CODES
        self.pressed_button = None

        # Specify capabilities for our virtual input device.
        # The maximum values are w - 1 and h - 1 because the coordinate range is 0 .. w - 1 / 0 .. h - 1.
        self.capabilities = {
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
            e.EV_REL: [e.REL_WHEEL],
            e.EV_ABS: [
                    (e.ABS_X, AbsInfo(value=0, min=0, max=self.window_width - 1, fuzz=0, flat=0, resolution=0)),
                    (e.ABS_Y, AbsInfo(0, 0, self.window_height - 1, 0, 0, 0))],
        }

        try:
            self.device = UInput(self.capabilities, name='TipTrack Pen', version=0x3)
        except UInputError:
            print('\n[MouseInputGenerator]: Error: '
                  'Missing permission to open "/dev/uinput" for writing. Run the following command in your terminal:')
            print('\nsudo chmod +0666 /dev/uinput\n')
            raise

    def sync_event(self):
        """ Send all queued events to the OS """
        self.device.syn()

    def move_event(self, x, y):
        """ Queue a movement of the mouse cursor to the given position.

            Coordinates outside of the screen are clamped instead of being discarded. Otherwise, a pen event that
            leaves the projection area during a drag would freeze the cursor.
        """
        x = max(0, min(int(round(x)), self.window_width - 1))
        y = max(0, min(int(round(y)), self.window_height - 1))

        self.device.write(e.EV_ABS, e.ABS_X, x)
        self.device.write(e.EV_ABS, e.ABS_Y, y)

    def set_button_state(self, button):
        """ Queue the events needed to bring the physical button state in line with the requested one.

            button: None to release everything, otherwise one of the keys of BUTTON_CODES.

            Switching directly from one button to another releases the old one and presses the new one within the
            same event packet.
        """
        if button == self.pressed_button:
            return

        if self.pressed_button is not None:
            self.device.write(e.EV_KEY, BUTTON_CODES[self.pressed_button], 0)

        if button is not None:
            self.device.write(e.EV_KEY, BUTTON_CODES[button], 1)

        self.pressed_button = button

    def release_all(self):
        """ Release a currently pressed button (if any) and send the event immediately """
        if self.pressed_button is not None:
            self.set_button_state(None)
            self.sync_event()

    def close(self):
        self.release_all()
        self.device.close()
