import unittest

import bootstrap
from relics.simulation import Action, Observation, Phase, RerollSimulation, Screen
from relics.vision import RelicReading


MISS = RelicReading(True, (6, 3, 6, 4, None))
MATCH = RelicReading(True, (6, 4, 6, 4, None))
TARGET = (0, 4, 0, 4, 0)


class RerollSimulationTests(unittest.TestCase):
    def start(self, max_rolls=2, minimums=TARGET, **timeouts):
        self.sim = RerollSimulation(minimums, max_rolls, now=0, **timeouts)
        self.frame_id = 0
        self.actions = []

    def see(self, screen, *, now=0, frame_id=None, **fields):
        self.frame_id += 1
        action = self.sim.observe(
            Observation(self.frame_id if frame_id is None else frame_id, screen, **fields),
            now=now,
        )
        if action:
            self.actions.append(action)
        if action is Action.CONFIRM_PURCHASE:
            self.sim.dispatch_payment(lambda: None)
        if self.sim.max_rolls is not None:
            self.assertLessEqual(self.sim.started_rolls, self.sim.max_rolls)
        return action

    def menu(self, **fields):
        return self.see(Screen.MENU, **{'price': 200, **fields})

    def orange(self, **fields):
        return self.see(Screen.CONFIRM, **{'price': 200, **fields})

    def refund(self, **fields):
        return self.see(Screen.MENU, **{'chests_returned': True, 'open_all_available': True, **fields})

    def roll(self, result=MISS):
        self.assertEqual(self.menu(), Action.ARM_PURCHASE)
        self.assertEqual(self.orange(), Action.CONFIRM_PURCHASE)
        self.assertEqual(self.refund(), Action.OPEN_ALL)
        self.assertIsNone(self.see(Screen.PROCESSING))
        return self.see(Screen.LOOT, reading=result)

    def test_already_met_and_unlimited_budget_never_click(self):
        for budget, reason in ((2, 'All minimums met'), (None, 'All minimums met')):
            with self.subTest(budget=budget):
                self.start(budget)
                self.assertIsNone(self.see(Screen.OVERVIEW, reading=MATCH))
                self.assertIn(reason, self.sim.stop_reason)
                self.assertEqual(self.actions, [])
                self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (0, 0))

    def test_roll_limits(self):
        for budget, attempts in ((0, 0), (1, 1), (2, 2), (5, 5)):
            with self.subTest(budget=budget):
                self.start(budget)
                self.see(Screen.OVERVIEW, reading=MISS)
                for _ in range(attempts):
                    self.roll()
                self.assertEqual(self.actions.count(Action.CONFIRM_PURCHASE), attempts)
                self.assertEqual(self.actions.count(Action.OPEN_ALL), attempts)
                self.assertEqual(self.sim.started_rolls, attempts)
                self.assertIn('Session roll limit', self.sim.stop_reason)

    def test_delays_allow_no_duplicate_confirmation_or_opening(self):
        self.start()
        self.see(Screen.OVERVIEW, reading=MISS)
        self.assertEqual(self.menu(), Action.ARM_PURCHASE)
        self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (0, 0))
        self.assertIsNone(self.menu(now=2))
        self.assertEqual(self.orange(now=3), Action.CONFIRM_PURCHASE)
        self.assertIsNone(self.orange(now=4))
        self.assertIsNone(self.menu(now=5))
        self.assertIsNone(self.refund(now=6, open_all_available=False))
        self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (1, 0))
        self.assertIsNone(self.refund(now=7, chests_returned=False))
        self.assertEqual(self.refund(now=9), Action.OPEN_ALL)
        self.assertIsNone(self.refund(now=10))
        self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (1, 0))
        self.assertEqual(self.actions, [Action.DISMISS_RESULT, Action.ARM_PURCHASE,
                                        Action.CONFIRM_PURCHASE, Action.OPEN_ALL])

    def test_closed_landing_toggles_once_and_waits_for_the_open_panel(self):
        self.start()
        self.assertEqual(self.see(Screen.LOOT, reading=MISS), Action.DISMISS_RESULT)
        self.assertIsNone(self.see(Screen.LOOT, reading=MISS))
        self.assertIsNone(self.see(Screen.UNKNOWN))
        self.assertEqual(self.menu(price=None, purchase_controls_hidden=True), Action.SHOW_PURCHASE)
        self.assertIsNone(self.menu(price=None, purchase_controls_hidden=True))
        self.assertIsNone(self.see(Screen.UNKNOWN))
        self.assertEqual(self.menu(), Action.ARM_PURCHASE)

    def test_identical_divines_are_new_only_after_processing_and_fresh_loot(self):
        self.start()
        self.see(Screen.LOOT, reading=MISS)
        self.menu()
        self.orange()
        self.refund()
        self.assertIsNone(self.sim.latest_result)
        self.see(Screen.PROCESSING)
        self.assertIsNone(self.see(Screen.LOOT, reading=MISS, frame_id=1))
        self.assertEqual(self.sim.completed_rolls, 0)
        self.assertEqual(self.see(Screen.LOOT, reading=MISS), Action.DISMISS_RESULT)
        self.assertEqual(self.sim.completed_rolls, 1)
        self.assertIsNone(self.roll(MATCH))
        self.assertEqual(self.sim.completed_rolls, 2)
        self.assertIn('All minimums met', self.sim.stop_reason)

    def test_fresh_loot_can_arrive_between_processing_polls(self):
        self.start(max_rolls=1)
        self.see(Screen.OVERVIEW, reading=MISS)
        self.menu()
        self.orange()
        self.refund()
        self.assertIsNone(self.see(Screen.LOOT, reading=MISS))
        self.assertEqual(self.sim.completed_rolls, 1)
        self.assertIn('roll limit', self.sim.stop_reason)

    def test_missing_portal_stops_only_when_required(self):
        self.start(minimums=(0, 4, 0, 0, 1))
        self.assertIsNone(self.see(Screen.OVERVIEW, reading=MISS))
        self.assertIn('Rainbow Portal Chance', self.sim.stop_reason)
        self.assertEqual(self.actions, [])
        self.start(minimums=(0, 4, 0, 0, 1))
        self.see(Screen.OVERVIEW, reading=RelicReading(True, (6, 3, 6, 4, 1)))
        self.assertIsNone(self.roll())
        self.assertIn('Rainbow Portal Chance', self.sim.stop_reason)
        self.assertEqual(self.sim.started_rolls, 1)

    def test_ambiguous_outcome_never_retries(self):
        for screen, time, reason in ((Screen.OVERVIEW, 1, 'Unexpected'),
                                     (Screen.CONFIRM, 8, 'may have been declined')):
            with self.subTest(reason=reason):
                self.start()
                self.see(Screen.OVERVIEW, reading=MISS)
                self.menu()
                self.orange()
                self.assertIsNone(self.see(screen, now=time))
                self.assertIn(reason, self.sim.stop_reason)
                self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (1, 0))
                self.assertIsNone(self.refund())
                self.assertEqual(self.actions.count(Action.CONFIRM_PURCHASE), 1)

    def test_abort_before_and_after_arming(self):
        failures = [
            (Screen.MENU, {'f8': True}, 'F8'),
            (Screen.MENU, {'focused': False}, 'focus'),
            (Screen.MENU, {'now': 2}, 'Timed out'),
            (Screen.PROCESSING, {}, 'Unexpected'),
        ]
        for armed in (False, True):
            for screen, fields, reason in failures:
                with self.subTest(armed=armed, reason=reason):
                    self.start(session_timeout=2)
                    self.see(Screen.OVERVIEW, reading=MISS)
                    if armed:
                        self.menu()
                    self.assertIsNone(self.see(screen, **fields))
                    self.assertEqual(self.sim.phase, Phase.STOPPED)
                    self.assertIn(reason, self.sim.stop_reason)
                    self.assertIsNone(self.orange())
                    self.assertNotIn(Action.CONFIRM_PURCHASE, self.actions)

    def test_f8_after_confirmation_preserves_session_counters(self):
        self.start()
        self.see(Screen.OVERVIEW, reading=MISS)
        self.menu()
        self.orange()
        self.assertIsNone(self.see(Screen.MENU, f8=True, chests_returned=True,
                                   open_all_available=True))
        self.assertIn('F8', self.sim.stop_reason)
        self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (1, 0))
        self.assertIsNone(self.refund())

    def test_opening_deadline_stops_on_unfinished_or_late_result(self):
        self.start(opening_timeout=2)
        self.see(Screen.OVERVIEW, reading=MISS)
        self.menu()
        self.orange()
        self.refund()
        self.assertIsNone(self.see(Screen.PROCESSING, now=1))
        self.assertIsNone(self.see(Screen.LOOT, now=2, reading=MATCH))
        self.assertIn('Timed out', self.sim.stop_reason)
        self.assertEqual(self.sim.completed_rolls, 0)
        self.assertEqual((self.sim.started_rolls, self.sim.completed_rolls), (1, 0))
