import bootstrap
import queue
import sys
import tempfile
import time
from ctypes import byref, wintypes
from pathlib import Path

from core.storage import RUNTIME
from core.windows import StopHotkey, dpi_aware, user32
from obelisk.model import Settings
from obelisk.runner import Runner
from obelisk.vision import Vision
import obelisk.runner as runner_module


class MenuVerification:
    def __init__(self, runner, vision, *, allow_navigation=True):
        self.runner, self.vision = runner, vision
        self.desktop = runner.desktop
        self.click, self.hold, self.event = self.desktop.click, self.desktop.hold, self.desktop._event
        self.desktop.click, self.desktop.hold, self.desktop._event = self.checked_click, self.checked_hold, self.checked_event
        self.runner.vision = self
        self.clicks = 0
        self.allowed_point = None
        self.observed = None
        self.initial_scene = None
        self.reading = None
        self.allow_navigation = allow_navigation

    def observe(self, image):
        obs, preview = self.vision.observe(image)
        self.observed = obs
        if self.initial_scene is None:
            self.initial_scene = obs.scene
        valid_start = self.initial_scene == 'menu' or (
            self.allow_navigation and self.initial_scene == 'navigation')
        if not valid_start or obs.scene in ('fight', 'return'):
            self.runner.stop('Unexpected starting screen or transition in menu verification.')
        elif (obs.scene == 'menu' and {'menu', 'attack'} <= obs.targets.keys()
              and obs.seconds is not None and (self.clicks or self.initial_scene == 'menu')):
            self.reading = (obs.raw['cooldown'], obs.seconds)
            self.runner.stop('Obelisk menu and Attack cooldown verified.')
        return obs, preview

    def checked_click(self, point, viewport):
        obs = self.observed
        if (not self.allow_navigation or self.clicks
                or self.initial_scene != 'navigation' or obs.scene != 'navigation'
                or obs.shortcut_motif is None or obs.targets.get('shortcut') != point):
            raise RuntimeError('Only one recognition-confirmed shortcut click is allowed.')
        self.allowed_point = self.desktop.point(point, viewport)
        try:
            self.click(point, viewport)
        finally:
            self.allowed_point = None

    def checked_hold(self, point, viewport):
        if self.allowed_point is None:
            raise RuntimeError('Fight input is disabled for this verification.')
        self.hold(point, viewport)

    def checked_event(self, flags):
        if flags == 0x0002:
            pos = wintypes.POINT()
            if (self.allowed_point is None or self.clicks or not self.desktop.foreground()
                    or not user32.GetCursorPos(byref(pos)) or (pos.x, pos.y) != self.allowed_point):
                raise RuntimeError('Cursor or foreground check refused the shortcut click.')
            self.event(flags)
            self.clicks += 1
        else:
            self.event(flags)

    def summary(self):
        return (f'Start: {self.initial_scene}; cooldown: {self.reading}; shortcut clicks: {self.clicks}; '
                f'completed fights: {self.runner.stats.attempts}; reason: {self.runner.stop_reason}')


def foreground_check(vision):
    desktop = Runner(queue.Queue()).desktop
    title = desktop.find()
    hotkey = StopHotkey()
    try:
        deadline = time.monotonic() + 30
        while not desktop.foreground() or user32.IsIconic(desktop.hwnd):
            if hotkey.pressed() or time.monotonic() >= deadline:
                print('Game foreground wait ended. No input sent.')
                return
            time.sleep(.1)
        for allow_navigation in (True, False):
            runner = Runner(queue.Queue())
            runner.desktop.hwnd = desktop.hwnd
            check = MenuVerification(runner, vision, allow_navigation=allow_navigation)
            runner.start(Settings(hours=0.01), game_title=title)
            while runner.running:
                if hotkey.pressed():
                    runner.stop('Stopped with F8')
                runner.thread.join(.03)
            print(check.summary(), flush=True)
            if (check.reading is None or check.initial_scene != 'navigation'
                    or runner.stop_reason != 'Obelisk menu and Attack cooldown verified.'):
                break
    finally:
        hotkey.close()


def window_check(vision):
    from ui.shell import Companion, FEATURES

    app = Companion()
    app.title('Obelisk Companion - shortcut verification')
    app.show_feature(next(f for f in FEATURES if f.id == 'obelisk'), remember=False)
    panel = app.panels['obelisk']
    panel.save_preferences = lambda: None
    check = MenuVerification(panel.runner, vision)
    panel.start_button.configure(text='Verify menu only')
    panel.test_button.configure(state='disabled')

    def poll():
        if check.runner.thread is None or check.runner.running:
            app.after(100, poll)
            return
        summary = check.summary()
        print(summary, flush=True)
        try:
            RUNTIME.mkdir(parents=True, exist_ok=True)
            (RUNTIME / 'shortcut-live-result.txt').write_text(summary + '\n', encoding='utf-8')
        except OSError as error:
            print(f'Could not save the verification result: {error}', flush=True)
        panel.start_button.configure(state='disabled')
        panel.test_button.configure(state='disabled')

    app.after(100, poll)
    app.mainloop()


if __name__ == '__main__':
    dpi_aware()
    with tempfile.TemporaryDirectory() as directory:
        runner_module.RUNTIME = Path(directory)
        vision = Vision()
        if '--foreground' in sys.argv:
            foreground_check(vision)
        else:
            window_check(vision)
