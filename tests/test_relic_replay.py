from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import bootstrap
from PIL import Image

from core.input_errors import MouseDownNotSent
from relics.live_trial import TrialClicks, run_auto_reroll
from relics.replay import DispatchState, FakeClicks, RerollReplay
from relics.simulation import Action, RerollSimulation, Screen
from relics.vision import RelicReading


MISS = RelicReading(True, (6, 3, 6, 4, None))
FRAMES = {
    1: dict(screen=Screen.LOOT, reading=MISS),
    2: dict(screen=Screen.MENU, price=200),
    3: dict(screen=Screen.CONFIRM, price=200),
    4: dict(screen=Screen.MENU, chests_returned=True, open_all_available=True),
    5: dict(screen=Screen.PROCESSING),
}


class RelicReplayTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def test_goal_verification_blocks_and_counts_payment_at_dispatch(self):
        desktop = Mock()
        clicks = TrialClicks(desktop, lambda: False, block_input=True)
        with self.assertRaisesRegex(RuntimeError, 'blocked DISMISS_RESULT'):
            clicks.record(Action.DISMISS_RESULT)
        self.assertEqual(clicks.blocked_payment_attempts, 0)
        with self.assertRaisesRegex(RuntimeError, 'blocked CONFIRM_PURCHASE'):
            clicks.record(Action.CONFIRM_PURCHASE)
        self.assertEqual(clicks.blocked_payment_attempts, 1)
        desktop.point.assert_not_called()
        desktop.click_current.assert_not_called()

    def test_changed_orange_control_does_not_dispatch_payment(self):
        desktop = Mock()
        desktop.abort.is_set.return_value = False
        before = Image.new('RGB', (1200, 800))
        after = before.copy()
        after.putpixel((982, 219), (255, 128, 0))
        desktop.capture.return_value = after
        clicks = TrialClicks(desktop, lambda: False, supervised=False)
        clicks.decision_image = before
        clicks.decision_screen = Screen.CONFIRM
        clicks.viewport = (0, 0, 1200, 800)
        with self.assertRaisesRegex(RuntimeError, 'controls changed'):
            clicks.record(Action.CONFIRM_PURCHASE)
        self.assertEqual(clicks.actions, [])
        desktop.click_current.assert_not_called()

    def test_denied_handoff_never_captures_or_clicks(self):
        desktop = Mock()
        desktop.foreground.return_value = False
        clicks, updates = FakeClicks(), []
        with patch('core.windows.time.monotonic', side_effect=[0, 3]):
            run_auto_reroll((0, 1, 0, 0, 0), 1, Event(), updates.append,
                            desktop=desktop, clicks=clicks)
        desktop.focus.assert_called_once()
        desktop.capture.assert_not_called()
        self.assertEqual(clicks.actions, [])
        self.assertIn('foreground', updates[-2].message)

    def test_free_summary_dismissal_requires_fresh_menu(self):
        desktop = Mock()
        desktop.capture.side_effect = [Image.new('L', (1, 1), i) for i in range(3)]
        clicks, updates = FakeClicks(), []
        screens = [Screen.OVERVIEW, Screen.OVERVIEW, Screen.MENU]
        with patch('relics.live_trial.normalize', return_value=(None, (0, 0, 1, 1))):
            run_auto_reroll((0, 1, 0, 0, 0), 1, Event(), updates.append,
                            desktop=desktop, clicks=clicks, verify_handoff='dismiss',
                            recognize=lambda frame: {'screen': screens[frame.getpixel((0, 0))]})
        self.assertEqual(clicks.actions, [Action.DISMISS_RESULT])
        self.assertEqual(updates[-2].started, 0)
        self.assertIn('fresh Relics menu', updates[-2].message)

    def start(self, name):
        self.clicks = FakeClicks()
        self.sim = RerollSimulation((0, 4, 0, 0, 0), 1, now=0)
        self.replay = RerollReplay(self.sim, 'game', lambda im: FRAMES[im.getpixel((0, 0))],
                                   lambda: self.state, self.clicks)
        self.state = DispatchState(self.replay.session, 'game')

    def capture(self, number):
        return self.replay.capture(lambda: Image.new('L', (1, 1), number))

    def submit(self, number):
        self.assertTrue(self.replay.observe(self.replay.read(self.capture(number)), now=1))
        return self.replay.dispatch()

    def test_delayed_old_ocr_is_rejected_and_identical_fresh_loot_is_accepted(self):
        self.start('old-ocr')
        self.assertTrue(self.submit(1))
        self.assertTrue(self.submit(2))
        self.assertTrue(self.submit(3))
        old_loot = self.capture(1)  # Captured before the pending Open All is dispatched.
        old_processing = self.capture(5)
        self.assertTrue(self.replay.observe(self.replay.read(self.capture(4)), now=1))
        self.assertTrue(self.replay.dispatch())
        self.assertEqual(self.clicks.actions[-1], Action.OPEN_ALL)
        self.assertFalse(self.replay.observe(self.replay.read(old_processing), now=1))
        self.assertFalse(self.submit(5))

        delayed_result = self.replay.read(old_loot)
        self.assertEqual(delayed_result.observation.reading, MISS)
        self.assertEqual(delayed_result.observation.frame_id, old_loot.id)
        self.assertFalse(self.replay.observe(delayed_result, now=1))
        self.assertEqual(self.sim.completed_rolls, 0)
        self.assertFalse(self.submit(1))
        self.assertEqual(self.sim.completed_rolls, 1)
        self.assertEqual(self.sim.latest_result, MISS)

    def test_new_capture_blocks_pending_payment_dispatch(self):
        self.start('new-capture')
        self.submit(1)
        self.submit(2)
        self.assertTrue(self.replay.observe(self.replay.read(self.capture(3)), now=1))
        self.capture(2)
        self.assertFalse(self.replay.dispatch())
        self.assertNotIn(Action.CONFIRM_PURCHASE, self.clicks.actions)
        self.assertEqual(self.sim.started_rolls, 0)
        self.assertIn('screen changed', self.sim.stop_reason)

    def test_dispatch_rechecks_f8_focus_and_session_after_payment_decision(self):
        for name, reason in (('f8', 'F8'), ('focus', 'focus'), ('session', 'session changed')):
            with self.subTest(name=name):
                self.start(name)
                self.assertTrue(self.submit(1))
                self.assertTrue(self.submit(2))
                self.clicks.actions.clear()
                self.assertTrue(self.replay.observe(self.replay.read(self.capture(3)), now=1))
                self.assertEqual(self.replay.pending_action, Action.CONFIRM_PURCHASE)
                self.state = DispatchState(
                    object() if name == 'session' else self.replay.session,
                    'other window' if name == 'focus' else 'game',
                    stopped=name == 'f8',
                )
                self.assertFalse(self.replay.dispatch())
                self.assertIn(reason, self.sim.stop_reason)
                self.state = DispatchState(self.replay.session, 'game')
                self.assertFalse(self.replay.dispatch())
                self.assertEqual(self.clicks.actions, [])
                self.assertEqual(self.sim.started_rolls, 0)

    def test_ambiguous_dispatch_consumes_one_slot_and_new_session_starts_fresh(self):
        for error, started in ((MouseDownNotSent('Windows declined'), 0),
                               (RuntimeError('Interrupted at dispatch'), 1)):
            with self.subTest(error=error):
                self.start('dispatch')
                self.submit(1)
                self.submit(2)
                self.replay.observe(self.replay.read(self.capture(3)), now=1)

                def reject(action, *, dispatch):
                    dispatch(Mock(side_effect=error))

                with patch.object(self.clicks, 'record', side_effect=reject):
                    with self.assertRaises(RuntimeError):
                        self.replay.dispatch()
                self.assertEqual(self.sim.started_rolls, started)
                self.assertEqual(self.sim.completed_rolls, 0)
                self.assertFalse(self.replay.dispatch())
                self.start('new-session')
                self.assertTrue(self.submit(1))
                self.assertEqual(self.sim.started_rolls, 0)

    def test_live_trial_payment_limit_survives_new_receiver(self):
        desktop = Mock()
        desktop.point.return_value = (100, 100)
        desktop.abort.is_set.return_value = False
        def cursor(pointer):
            pointer._obj.x = pointer._obj.y = 100
            return True
        with (patch('relics.live_trial.TRIAL_LIMIT', self.directory / 'trial.used'),
              patch('relics.live_trial.user32.SetCursorPos', return_value=True),
              patch('relics.live_trial.user32.GetCursorPos', side_effect=cursor),
              patch('relics.live_trial.sleep')):
            TrialClicks(desktop, lambda: False).record(Action.CONFIRM_PURCHASE)
            with self.assertRaisesRegex(RuntimeError, 'already used'):
                TrialClicks(desktop, lambda: False).record(Action.CONFIRM_PURCHASE)
        self.assertEqual(desktop.click_current.call_count, 1)

    def test_auto_reroll_through_panel_runner(self):
        match = RelicReading(True, (6, 4, 6, 4, None))
        for limit, initial, final, buys, reason in (
            (3, MISS, match, 2, 'All minimums met.'),
            (None, MISS, match, 2, 'All minimums met.'),
            (0, MISS, MISS, 0, 'Session roll limit reached.'),
            (2, MISS, MISS, 2, 'Session roll limit reached.'),
            (5, MISS, MISS, 5, 'Session roll limit reached.'),
            (3, match, match, 0, 'All minimums met.'),
        ):
            with self.subTest(limit=limit, initial=initial):
                frames = [dict(screen=Screen.OVERVIEW, reading=initial)]
                for i in range(buys):
                    frames.extend((
                        FRAMES[2], FRAMES[3], FRAMES[4], FRAMES[5],
                        dict(screen=Screen.LOOT, reading=final if i == buys-1 else MISS),
                    ))
                desktop = Mock()
                desktop.capture.side_effect = [Image.new('L', (1, 1), i) for i in range(len(frames))]
                receiver, updates = FakeClicks(), []
                run_auto_reroll((0, 4, 0, 0, 0), limit, Event(), updates.append,
                                desktop=desktop, hotkey=Mock(pressed=lambda: False), clicks=receiver,
                                recognize=lambda image: frames[image.getpixel((0, 0))], pause=0)
                self.assertEqual(receiver.actions.count(Action.CONFIRM_PURCHASE), buys)
                self.assertEqual(receiver.actions.count(Action.OPEN_ALL), buys)
                end = updates[-2]
                self.assertEqual((end.completed, end.started, end.max_rolls, end.message),
                                 (buys, buys, limit, reason))

    def test_unlimited_runner_stops_on_f8_while_waiting_for_returned_chests(self):
        desktop = Mock()
        desktop.capture.side_effect = [Image.new('L', (1, 1), i) for i in (1, 2, 3, 3, 3)]
        receiver, updates = FakeClicks(), []
        abort = Event()
        original_capture = desktop.capture.side_effect

        def capture():
            image = next(original_capture)
            if desktop.capture.call_count == 5:
                abort.set()
            return image

        desktop.capture.side_effect = capture
        run_auto_reroll((0, 4, 0, 0, 0), None, abort, updates.append, desktop=desktop,
                        clicks=receiver, recognize=lambda image: FRAMES[image.getpixel((0, 0))],
                        pause=0)
        self.assertEqual(receiver.actions.count(Action.CONFIRM_PURCHASE), 1)
        self.assertNotIn(Action.OPEN_ALL, receiver.actions)
        self.assertEqual(updates[-2].started, 1)
        self.assertIsNone(updates[-2].max_rolls)
        self.assertIn('F8', updates[-2].message)

    def test_two_roll_trial_slots_are_durable_and_bounded(self):
        desktop = Mock()
        desktop.point.return_value = (100, 100)
        desktop.abort.is_set.return_value = False

        def cursor(pointer):
            pointer._obj.x = pointer._obj.y = 100
            return True

        slots = tuple(self.directory / f'trial-{number}.used' for number in (1, 2))
        with (patch('relics.live_trial.TWO_ROLL_LIMITS', slots),
              patch('relics.live_trial.user32.SetCursorPos', return_value=True),
              patch('relics.live_trial.user32.GetCursorPos', side_effect=cursor),
              patch('relics.live_trial.sleep')):
            clicks = TrialClicks(desktop, lambda: False, supervised=2)
            clicks.record(Action.CONFIRM_PURCHASE)
            with self.assertRaisesRegex(RuntimeError, 'already used'):
                TrialClicks(desktop, lambda: False, supervised=2).record(Action.CONFIRM_PURCHASE)
            clicks.record(Action.CONFIRM_PURCHASE)
            with self.assertRaisesRegex(RuntimeError, 'Both'):
                clicks.record(Action.CONFIRM_PURCHASE)
        self.assertTrue(all(slot.exists() for slot in slots))
        self.assertEqual(desktop.click_current.call_count, 2)

    def test_verification_allowance_is_shared_across_receivers(self):
        desktop = Mock()
        desktop.point.return_value = (100, 100)
        desktop.abort.is_set.return_value = False

        def cursor(pointer):
            pointer._obj.x = pointer._obj.y = 100
            return True

        slots = (self.directory / 'first.used', self.directory / 'second.used')
        with (patch('relics.live_trial.VERIFICATION_LIMITS', slots),
              patch('relics.live_trial.user32.SetCursorPos', return_value=True),
              patch('relics.live_trial.user32.GetCursorPos', side_effect=cursor),
              patch('relics.live_trial.sleep')):
            for _ in slots:
                TrialClicks(desktop, lambda: False, supervised=20).record(Action.CONFIRM_PURCHASE)
            with self.assertRaisesRegex(RuntimeError, 'allowance has been used'):
                TrialClicks(desktop, lambda: False, supervised=20).record(Action.CONFIRM_PURCHASE)
        self.assertEqual(desktop.click_current.call_count, len(slots))
