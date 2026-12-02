"""Run the guarded auto-reroll session with live or simulated dependencies."""

from dataclasses import dataclass
import ctypes
import os
from pathlib import Path
from time import monotonic, sleep

from core.windows import Desktop, W, move_cursor, user32, wait_for_game_focus
from core.storage import RUNTIME
from obelisk.vision import normalize
from relics.replay import DispatchState, RerollReplay
from relics.replay_vision import ReplayVision, same_click_evidence
from relics.simulation import Action, Phase, RerollSimulation, Screen


LEGACY_TRIAL_LIMIT = Path(__file__).resolve().parents[1] / 'runtime' / 'relic-live-trial.used'
TRIAL_LIMIT = RUNTIME / 'relic-live-trial.used'
TWO_ROLL_LIMITS = tuple(RUNTIME / f'relic-two-roll-trial-{number}.used' for number in (1, 2))
VERIFICATION_LIMITS = tuple(RUNTIME / f'relic-verification-4000-{number:02}.used'
                            for number in range(1, 21))


def verification_budget_left():
    return 200 * sum(not slot.exists() for slot in VERIFICATION_LIMITS)


POSITIONS = {
    Action.SHOW_SUMMARY: (580, 175),
    Action.DISMISS_RESULT: (824, 640),
    Action.SHOW_PURCHASE: (738, 125),
    Action.ARM_PURCHASE: (1015, 230),
    Action.CONFIRM_PURCHASE: (1015, 230),
    Action.OPEN_ALL: (1005, 125),
}


class TrialClicks:
    def __init__(self, desktop, stopped, supervised=True, *, block_input=False):
        self.desktop = desktop
        self.stopped = stopped
        self.viewport = None
        self.decision_image = None
        self.decision_screen = None
        self.actions = []
        self.supervised = supervised
        self.block_input = block_input
        self.blocked_payment_attempts = 0

    def record(self, action, *, dispatch=None):
        if self.block_input:
            if action is Action.CONFIRM_PURCHASE:
                self.blocked_payment_attempts += 1
            raise RuntimeError(f'Verification blocked {action.name} before input dispatch.')
        if self.stopped() or self.desktop.abort.is_set() or not self.desktop.foreground():
            raise RuntimeError('The trial stopped before click dispatch.')
        if self.decision_image is not None and not same_click_evidence(
            self.decision_image, self.desktop.capture(), self.viewport, action, self.decision_screen
        ):
            raise RuntimeError('The game controls changed before the click.')
        if self.supervised and action is Action.CONFIRM_PURCHASE:
            if self.supervised == 20:
                for slot in VERIFICATION_LIMITS:
                    try:
                        self.claim_attempt(slot)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise RuntimeError('The 4,000-gem verification allowance has been used.')
            elif self.supervised == 2:
                dispatched = self.actions.count(Action.CONFIRM_PURCHASE)
                if dispatched >= len(TWO_ROLL_LIMITS):
                    raise RuntimeError('Both supervised payment attempts have been used.')
                self.claim_fixed_attempt(TWO_ROLL_LIMITS[dispatched])
            else:
                if LEGACY_TRIAL_LIMIT.exists():
                    raise RuntimeError('The live trial payment authorization was already used.')
                self.claim_fixed_attempt(TRIAL_LIMIT)
        if self.stopped() or self.desktop.abort.is_set() or not self.desktop.foreground():
            raise RuntimeError('The trial stopped before click dispatch.')
        x, y = self.desktop.point(POSITIONS[action], self.viewport)
        cursor_error = move_cursor(x, y) or 0
        point = W.POINT()
        deadline = monotonic() + .12
        while True:
            if self.stopped() or not self.desktop.foreground():
                raise RuntimeError('The trial stopped before mouse down.')
            if user32.GetCursorPos(ctypes.byref(point)) and (point.x, point.y) == (x, y):
                break
            if monotonic() >= deadline:
                raise RuntimeError(f'Cursor target {(x, y)}, observed {(point.x, point.y)}. '
                                   f'SetCursorPos error {cursor_error}.')
            sleep(.01)
        self.desktop.point(POSITIONS[action], self.viewport)
        if self.stopped():
            raise RuntimeError('The session stopped before mouse down.')
        if dispatch is None:
            self.desktop.click_current()
        else:
            self.desktop.click_current(dispatch=dispatch)
        self.actions.append(action)

    @staticmethod
    def claim_attempt(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('x', encoding='utf-8') as record:
            record.write('One payment dispatch authorized for the supervised trial.\n')
            record.flush()
            os.fsync(record.fileno())

    @staticmethod
    def claim_fixed_attempt(path):
        try:
            TrialClicks.claim_attempt(path)
        except FileExistsError as error:
            raise RuntimeError('The live trial payment authorization was already used.') from error


@dataclass(frozen=True)
class Progress:
    message: str
    completed: int
    started: int
    max_rolls: int | None
    reading: object
    blocked_payment_attempts: int | None = None


def run_auto_reroll(minimums, max_rolls, abort, report, *, supervised=False, desktop=None,
                    hotkey=None, clicks=None, recognize=None, pause=.05,
                    game_prepared=False, verify_handoff='', block_input=False):
    desktop = desktop if desktop is not None else Desktop()
    desktop.abort = abort
    stopped = lambda: abort.is_set() or (hotkey is not None and hotkey.pressed())
    if clicks is None or block_input:
        clicks = TrialClicks(desktop, stopped, supervised, block_input=block_input)
    sim = None
    capture = None
    reading = last_progress = None

    def update(message):
        nonlocal last_progress
        progress = Progress(message, sim.completed_rolls if sim else 0, sim.started_rolls if sim else 0,
                            max_rolls, reading,
                            clicks.blocked_payment_attempts if block_input else None)
        if progress != last_progress:
            report(progress)
            last_progress = progress

    try:
        if stopped():
            return
        if not game_prepared:
            desktop.find()
            desktop.focus()
        if not wait_for_game_focus(desktop, stopped):
            update('Stopped during game handoff.')
            return
        recognize = recognize if recognize is not None else ReplayVision()
        if verify_handoff:
            image = desktop.capture()
            observation = recognize(image)
            reading = observation.get('reading')
            screen = observation['screen']
            update(f'Verified foreground {desktop.hwnd}, screen {screen.name}.')
            if verify_handoff == 'dismiss':
                image = desktop.capture()
                if recognize(image)['screen'] != Screen.OVERVIEW:
                    raise RuntimeError('A recognized Summary is required before dismissal.')
                _, clicks.viewport = normalize(image)
                clicks.record(Action.DISMISS_RESULT)
                deadline = monotonic() + 3
                while not stopped() and desktop.foreground() and monotonic() < deadline:
                    if recognize(desktop.capture())['screen'] == Screen.MENU:
                        update('Summary dismissal verified on a fresh Relics menu capture.')
                        return
                    abort.wait(.1)
                raise RuntimeError('Summary dismissal was not verified.')
            while not stopped() and desktop.foreground():
                abort.wait(.05)
            update('Stopped after foreground verification.')
            return
        if supervised == 20 and not (max_rolls is not None and 1 <= max_rolls <= verification_budget_left() // 200):
            raise RuntimeError('Session budget exceeds the remaining verification allowance.')
        trial_limits = TWO_ROLL_LIMITS if supervised == 2 else (TRIAL_LIMIT, LEGACY_TRIAL_LIMIT)
        if supervised in (1, 2) and max_rolls != int(supervised):
            raise RuntimeError(f'The supervised trial requires a {200 * int(supervised)}-gem budget.')
        if supervised in (2, 20) and minimums != (0, 10, 0, 0, 0):
            raise RuntimeError('The trial requires Supernova 10 and all other minimums zero.')
        sim = RerollSimulation(minimums, max_rolls, now=monotonic(), transition_timeout=14)
        if supervised in (1, 2) and any(path.exists() for path in trial_limits):
            raise RuntimeError('The live trial payment authorization was already used.')
        replay = RerollReplay(
            sim, desktop.hwnd, recognize,
            lambda: DispatchState(replay.session if not abort.is_set() else None,
                                  desktop.hwnd if desktop.foreground() else None, stopped()),
            clicks,
        )
        first_capture = True
        while sim.phase is not Phase.STOPPED:
            if stopped() or not desktop.foreground():
                raise RuntimeError('The session stopped on F8, Stop, or focus loss.')
            capture = replay.capture(desktop.capture)
            result = replay.read(capture)
            prior_completed = sim.completed_rolls
            landing = sim.phase is Phase.MENU
            replay.observe(result, now=monotonic())
            if landing and sim.stop_reason and isinstance(clicks, TrialClicks) and not block_input:
                save_trial_frame(capture.image, 'latest-relic-navigation-error.png')
                try:
                    (RUNTIME / 'latest-relic-navigation-error.txt').write_text(
                        f'{sim.stop_reason}\n{result.observation!r}\n', encoding='utf-8')
                except OSError:
                    pass
            if supervised and sim.completed_rolls > prior_completed:
                save_trial_frame(capture.image, f'relic-trial-loot-{sim.completed_rolls}.png')
            if sim.latest_result is not None:
                reading = sim.latest_result
            if first_capture:
                update(f'Initial game screen: {result.observation.screen.name}.')
                first_capture = False
            sent = False
            if replay.pending_action is not None:
                action = replay.pending_action
                if isinstance(clicks, TrialClicks):
                    clicks.viewport = (recognize.viewport if isinstance(recognize, ReplayVision)
                                       else normalize(capture.image)[1])
                    clicks.decision_image = capture.image
                    clicks.decision_screen = result.observation.screen
                sent = replay.dispatch()
                if supervised and sent:
                    update(f'Dispatched {action.name}.')
                    if action in (Action.CONFIRM_PURCHASE, Action.OPEN_ALL):
                        save_trial_frame(capture.image, f'relic-trial-{action.name.lower()}-{sim.completed_rolls + 1}.png')
            update(sim.stop_reason or sim.phase.name.replace('_', ' ').capitalize())
            if not sent and sim.phase is not Phase.STOPPED:
                abort.wait(pause)
    except Exception as error:
        if sim:
            sim.stop(str(error))
        update(sim.stop_reason if sim else str(error))
    finally:
        try:
            if supervised and capture is not None:
                save_trial_frame(capture.image, 'latest-relic-trial.png')
            if block_input and capture is not None:
                save_trial_frame(capture.image, 'latest-relic-goal-verification.png')
            desktop.release()
        finally:
            if hotkey is not None:
                hotkey.close()
            report(None)


def save_trial_frame(image, name):
    try:
        image.save(RUNTIME / name)
    except OSError:
        pass
