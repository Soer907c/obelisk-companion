import itertools
import json
import queue
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import bootstrap
from PIL import Image
from core.windows import Desktop
from obelisk.model import Observation, Settings
from obelisk.runner import Runner
from obelisk.vision import ViewportError

class FakeDesktop:
    def __init__(self):
        self.abort = threading.Event()
        self.held = False
        self.actions = []
        self.frame = 0
        self.click_frames = []

    def find(self): return 'Test game'
    def focus(self): pass
    def foreground(self): return True
    def capture(self):
        self.frame += 1
        return Image.new('RGB', (8, 8))
    def release(self): self.held = False
    def hold(self, target, viewport):
        self.held = True
        self.actions.append('hold')
    def click(self, target, viewport):
        self.actions.append(target)
        self.click_frames.append((self.frame, target))

class FakeVision:
    def __init__(self, observations):
        self.frames = iter(observations)
        self.last = observations[-1]

    def observe(self, image):
        self.last = next(self.frames, self.last)
        if isinstance(self.last, Exception):
            raise self.last
        return self.last, image

def screen(scene, **kwargs):
    return Observation(scene=scene, targets={key: key for key in ('shortcut', 'attack', 'exit', 'return', 'hold')}, **kwargs)

class FightWorkflow(unittest.TestCase):
    def test_desktop_sends_no_mouse_down_if_cursor_is_off_target(self):
        desktop = Desktop()
        with patch.object(desktop, 'point', return_value=(80, 90)), \
             patch.object(desktop, '_event') as event, \
             patch('core.windows.move_cursor', return_value=None), \
             patch('core.windows.user32.GetCursorPos', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'recognized target'):
                desktop.hold((10, 20), (0, 0, 100, 100))
        event.assert_not_called()
        self.assertFalse(desktop.held)

    def test_desktop_checks_deadline_after_positioning_before_mouse_down(self):
        desktop = Desktop()
        desktop.allow_press = lambda: False

        def cursor_at_target(pointer):
            pointer._obj.x, pointer._obj.y = (80, 90)
            return True

        with patch.object(desktop, 'point', return_value=(80, 90)) as point, \
             patch.object(desktop, '_event') as event, \
             patch('core.windows.move_cursor', return_value=None), \
             patch('core.windows.user32.GetCursorPos', side_effect=cursor_at_target):
            desktop.hold((10, 20), (0, 0, 100, 100))
        self.assertEqual(point.call_count, 2)
        event.assert_not_called()
        self.assertFalse(desktop.held)

    def run_scenario(self, observations, settings, before_image=None):
        runner = Runner(queue.Queue())
        runner.desktop = FakeDesktop()
        runner.vision = FakeVision(observations)
        if before_image:
            capture = runner.desktop.capture
            def capture_with_event():
                image = capture()
                before_image(runner)
                return image
            runner.desktop.capture = capture_with_event
        runner.cancel.wait = lambda seconds: runner.cancel.is_set()
        clock = itertools.count(0, 1)
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        with patch('obelisk.runner.RUNTIME', Path(temporary)), \
             patch('obelisk.runner.keep_awake'), \
             patch.object(runner, '_watchdog', lambda: None), \
             patch('obelisk.runner.time.monotonic', lambda: next(clock)):
            runner._run(settings)
        self.assertFalse(runner.desktop.held)
        return runner

    def log_rows(self, runner):
        return [json.loads(line) for line in runner.logfile.read_text(encoding='utf-8').splitlines()]

    def test_full_cycle_and_attempt_limit(self):
        observations = [screen('navigation'),
                        screen('menu', seconds=0, level=70, hp=Decimal(100)),
                        screen('menu', seconds=0, level=70, hp=Decimal(100)),
                        screen('fight', seconds=3, total=Decimal(1)),
                        screen('fight', seconds=2, total=Decimal(10)),
                        screen('fight', seconds=0, total=Decimal(20)),
                        screen('fight', seconds=0, total=Decimal(20)),
                        screen('return'), screen('navigation'),
                        screen('menu', seconds=0, level=70, hp=Decimal(80))]
        runner = self.run_scenario(observations, Settings(max_attempts=1))
        self.assertEqual(runner.stats.attempts, 1)
        self.assertEqual(runner.stats.damages[0], 20)
        self.assertEqual(runner.stop_reason, 'Fight limit reached')
        self.assertEqual([a for a in runner.desktop.actions if a != 'hold'],
                         ['shortcut', 'attack'])

    def test_second_fight_after_return_and_cooldown(self):
        cycle = [screen('menu', seconds=0, level=70)] * 2 + [
            screen('fight', seconds=2, total=Decimal(1)),
            screen('fight', seconds=0, total=Decimal(10)),
            screen('fight', seconds=0, total=Decimal(10)),
            screen('return'), screen('navigation'),
            screen('menu', seconds=35, level=70)]
        runner = self.run_scenario(cycle * 2, Settings(max_attempts=2))
        self.assertEqual(runner.stop_reason, 'Fight limit reached')
        self.assertEqual(runner.stats.attempts, 2)
        self.assertEqual(runner.desktop.actions.count('attack'), 2)

    def test_second_fight_waits_for_two_fresh_zeros_after_countdown_read_gaps(self):
        ready = screen('menu', seconds=0, level=70)
        fight = [screen('fight', seconds=2, total=Decimal(1)),
                 screen('fight', seconds=0, total=Decimal(10)),
                 screen('fight', seconds=0, total=Decimal(10))]
        first_cycle = [ready, ready, *fight, screen('return'), screen('navigation')]
        waiting = [screen('menu', seconds=n, level=70) for n in (35, 33, 31, 29, 27, 25, 23, 21, None, 3)]
        confirmation = [ready, screen('menu', level=70), ready, screen('unknown'), ready, ready]
        second_ready = len(first_cycle + waiting + confirmation)
        runner = self.run_scenario(
            first_cycle + waiting + confirmation + fight + [screen('return'), screen('navigation'), ready],
            Settings(max_attempts=2),
        )
        self.assertEqual(runner.stop_reason, 'Fight limit reached')
        self.assertEqual(runner.stats.attempts, 2)
        self.assertEqual([frame for frame, target in runner.desktop.click_frames if target == 'attack'],
                         [2, second_ready])

    def test_unknown_screen_never_clicks(self):
        runner = self.run_scenario([screen('unknown')], Settings())
        self.assertEqual(runner.desktop.actions, [])
        self.assertIn('unrecognized', runner.stop_reason)
        self.assertTrue(runner.logfile.with_suffix('.png').is_file())
        self.assertEqual([r['attempt'] for r in self.log_rows(runner)
                          if r['message'] == 'Recovery attempt'], [1, 2, 3])

    def test_delayed_menu_and_flicker_keep_the_pending_click(self):
        hub = screen('navigation')
        unknown = screen('unknown')
        ready = screen('menu', seconds=0, level=70)
        runner = self.run_scenario([hub, *([unknown, hub] * 4), ready, unknown, ready, ready],
                                   Settings())
        self.assertEqual(runner.desktop.actions, ['shortcut', 'attack'])
        self.assertEqual(runner.desktop.click_frames[-1], (13, 'attack'))
        self.assertIn('expected fight screen', runner.stop_reason)

    def test_dim_shortcut_retries_only_after_a_fresh_bright_observation(self):
        dim = screen('navigation', shortcut_dimmed=True)
        bright = screen('navigation')
        runner = self.run_scenario([dim] * 8 + [bright], Settings())
        self.assertEqual(runner.desktop.click_frames, [(1, 'shortcut'), (9, 'shortcut')])
        self.assertIn('three attempts', runner.stop_reason)

    def test_viewport_error_recovers_and_new_incident_gets_its_own_attempts(self):
        hub = screen('navigation')
        runner = self.run_scenario([ViewportError('Bad viewport'), hub, screen('menu', seconds=31),
                                    screen('menu', seconds=30), screen('unknown')], Settings())
        self.assertEqual(runner.desktop.actions, ['shortcut'])
        rows = self.log_rows(runner)
        self.assertTrue(any(r.get('raw', {}).get('viewport_error') == 'Bad viewport' for r in rows))
        self.assertEqual([r['attempt'] for r in rows if r['message'] == 'Recovery attempt'], [1, 1, 2, 3])

    def test_mid_fight_unknown_never_navigates_without_victory_evidence(self):
        start = [screen('menu', seconds=0, level=70)] * 2
        active = [screen('fight', total=Decimal(3), seconds=12), ViewportError('Bad viewport')]
        for level, reason in [(70, 'expected fight progress'), (71, 'Obelisk defeated')]:
            with self.subTest(level=level):
                runner = self.run_scenario(start + active + [screen('navigation'),
                                           screen('menu', seconds=0, level=level)], Settings())
                self.assertEqual(runner.desktop.actions, ['attack', 'hold'])
                self.assertIn(reason, runner.stop_reason)
                self.assertEqual(runner.stats.attempts, 0)

    def test_same_fight_resumes_after_invalid_viewport(self):
        ready = screen('menu', seconds=0, level=70)
        fight = [screen('fight', seconds=s, total=Decimal(d)) for s, d in
                 [(5, 1), (4, 2), (3, 3), (2, 4), (0, 5), (0, 5)]]
        runner = self.run_scenario([ready, ready, fight[0], ViewportError('Bad viewport'), *fight[1:]],
                                   Settings(max_attempts=1))
        self.assertEqual(runner.stop_reason, 'Fight limit reached')
        self.assertEqual(runner.stats.attempts, 1)
        self.assertEqual(list(runner.stats.damages), [Decimal(5)])
        self.assertEqual(sum(r['message'] == 'Fight started' for r in self.log_rows(runner)), 1)

    def test_stop_focus_loss_and_deadline_block_input_during_recovery(self):
        def stop(runner):
            if runner.desktop.frame == 2:
                runner.stop('Stopped with F8')

        def lose_focus(runner):
            if runner.desktop.frame == 2:
                runner.desktop.foreground = lambda: False

        for event, hours, reason in [(stop, 6, 'Stopped with F8'),
                                     (lose_focus, 6, 'The game lost focus'),
                                     (None, 5/3600, 'Maximum run time reached')]:
            with self.subTest(reason=reason):
                runner = self.run_scenario([screen('unknown'), screen('navigation')],
                                           Settings(hours=hours), event)
                self.assertEqual(runner.desktop.actions, [])
                self.assertIn(reason, runner.stop_reason)

    def test_shortcut_requires_a_fresh_menu_before_fight_input(self):
        runner = self.run_scenario([screen('navigation'), screen('unknown'),
                                    screen('fight', seconds=25)], Settings())
        self.assertEqual(runner.desktop.actions, ['shortcut'])
        self.assertIn('menu was not confirmed', runner.stop_reason)

    def test_missing_cooldown_never_starts(self):
        runner = self.run_scenario([screen('menu', level=70, raw={'cooldown': '0:5?'})], Settings())
        self.assertEqual(runner.desktop.actions, [])
        self.assertEqual(runner.stop_reason, 'Cooldown could not be read reliably.')
        self.assertTrue(runner.logfile.with_name('latest-error.png').is_file())
        records = [json.loads(line) for line in runner.logfile.read_text(encoding='utf-8').splitlines()]
        failure = next(record for record in records if record['message'] == 'Cooldown unreadable')
        self.assertEqual(failure['raw'], '0:5?')
        self.assertEqual(failure['capture_size'], [8, 8])
        self.assertGreater(failure['unreadable_seconds'], Settings().unknown_seconds)

    def test_damage_stall_releases_and_stops(self):
        runner = self.run_scenario([screen('fight', seconds=30, total=Decimal(0))], Settings())
        self.assertIn('No confirmed damage progress', runner.stop_reason)

    def test_new_obelisk_stops_before_next_attack(self):
        runner = self.run_scenario([screen('menu', seconds=2, level=70),
                                    screen('menu', seconds=0, level=71)], Settings())
        self.assertEqual(runner.desktop.actions, [])
        self.assertIn('Obelisk defeated', runner.stop_reason)

