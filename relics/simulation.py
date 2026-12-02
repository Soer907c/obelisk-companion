"""Offline reroll state machine. Returned actions are simulation events."""

from dataclasses import dataclass
from enum import Enum, auto

from core.input_errors import MouseDownNotSent
from relics.calculator import DivineCounts, MAX_TARGET, REROLL_COST
from relics.vision import DIVINE_NAMES, RelicReading


class Screen(Enum):
    OVERVIEW = auto()
    LOOT = auto()
    MENU = auto()
    CONFIRM = auto()
    PROCESSING = auto()
    UNKNOWN = auto()


class Action(Enum):
    SHOW_SUMMARY = auto()
    DISMISS_RESULT = auto()
    SHOW_PURCHASE = auto()
    ARM_PURCHASE = auto()
    CONFIRM_PURCHASE = auto()
    OPEN_ALL = auto()


class Phase(Enum):
    INITIAL_RESULT = auto()
    MENU = auto()
    CONFIRMATION = auto()
    PAYMENT = auto()
    OPENING = auto()
    PROCESSING = auto()
    STOPPED = auto()


@dataclass(frozen=True)
class Observation:
    frame_id: int
    screen: Screen
    reading: RelicReading | None = None
    chests_returned: bool = False
    price: int | None = None
    open_all_available: bool = False
    focused: bool = True
    f8: bool = False
    purchase_controls_hidden: bool = False
    summary_available: bool = False

class RerollSimulation:
    """Consume fresh observations and emit at most one fake click per observation."""

    def __init__(self, minimums: DivineCounts, max_rolls: int | None, *, now: float,
                 transition_timeout: float = 8, opening_timeout: float = 60,
                 session_timeout: float = 3600):
        if len(minimums) != 5 or not any(minimums) or any(
            type(value) is not int or not 0 <= value <= MAX_TARGET for value in minimums
        ):
            raise ValueError('Set five minimums from 0 to 38, with at least one positive target.')
        if max_rolls is not None and (type(max_rolls) is not int or max_rolls < 0):
            raise ValueError('Roll limit must be a nonnegative whole number or unlimited.')
        self.minimums = minimums
        self.max_rolls = max_rolls
        self.transition_timeout = transition_timeout
        self.opening_timeout = opening_timeout
        self.session_deadline = now + session_timeout if max_rolls is not None else float('inf')
        self.deadline = now + transition_timeout
        self.phase = Phase.INITIAL_RESULT
        self.stop_reason = None
        self.last_frame_id = -1
        self.started_rolls = 0
        self.completed_rolls = 0
        self.latest_result = None
        self.purchase_controls_requested = False
        self.summary_requested = False

    def stop(self, reason: str) -> None:
        if self.phase is not Phase.STOPPED:
            self.stop_reason = reason
            self.phase = Phase.STOPPED

    def limit_reached(self) -> bool:
        return self.max_rolls is not None and self.started_rolls >= self.max_rolls

    def advance(self, phase: Phase, now: float, action: Action) -> Action:
        self.phase = phase
        wait = self.opening_timeout if phase is Phase.OPENING else self.transition_timeout
        self.deadline = now + wait
        return action

    def observe(self, frame: Observation, *, now: float) -> Action | None:
        if self.phase is Phase.STOPPED:
            return None
        if frame.f8:
            return self.stop('Stopped with F8.')
        if not frame.focused:
            return self.stop('Game lost focus.')
        if now >= self.session_deadline or now >= self.deadline:
            reason = {
                Phase.CONFIRMATION: 'Timed out waiting for orange purchase confirmation.',
                Phase.PAYMENT: 'Timed out waiting for returned chests and Open All. The purchase may have been declined.',
                Phase.MENU: 'Timed out waiting for an unambiguous relic purchase panel.',
            }.get(self.phase, f'Timed out while waiting in {self.phase.name.lower()}.')
            return self.stop(reason)
        if frame.frame_id <= self.last_frame_id:
            return None
        self.last_frame_id = frame.frame_id

        if self.phase is Phase.INITIAL_RESULT and frame.screen in (Screen.OVERVIEW, Screen.LOOT):
            return self.check_result(frame, now)
        if self.phase is Phase.INITIAL_RESULT and frame.screen is Screen.MENU and frame.summary_available:
            if not self.summary_requested:
                self.summary_requested = True
                return Action.SHOW_SUMMARY
            return None
        if self.phase is Phase.INITIAL_RESULT and self.summary_requested and frame.screen is Screen.UNKNOWN:
            return None  # The requested Summary may still be opening.
        if self.phase is Phase.MENU:
            if frame.screen in (Screen.OVERVIEW, Screen.LOOT, Screen.UNKNOWN):
                return None  # Dismissal is still in progress.
            if frame.screen is Screen.MENU:
                if frame.purchase_controls_hidden and frame.price is None:
                    if not self.purchase_controls_requested:
                        self.purchase_controls_requested = True
                        return Action.SHOW_PURCHASE
                    return None
                if frame.price == REROLL_COST:
                    self.latest_result = None
                    return self.advance(Phase.CONFIRMATION, now, Action.ARM_PURCHASE)
                return None
        if self.phase is Phase.CONFIRMATION:
            if frame.screen in (Screen.MENU, Screen.UNKNOWN):
                return None  # Wait for the orange button without clicking again.
            if frame.screen is Screen.CONFIRM:
                if frame.price == REROLL_COST and not self.limit_reached():
                    return self.advance(Phase.PAYMENT, now, Action.CONFIRM_PURCHASE)
                return self.stop('Purchase confirmation or roll limit could not be verified.')
        if self.phase is Phase.PAYMENT and frame.screen in (Screen.CONFIRM, Screen.MENU, Screen.UNKNOWN):
            if frame.chests_returned and frame.open_all_available:
                return self.advance(Phase.OPENING, now, Action.OPEN_ALL)
            return None
        if self.phase in (Phase.OPENING, Phase.PROCESSING):
            if frame.screen is Screen.PROCESSING:
                self.phase = Phase.PROCESSING
                return None
            if frame.screen in (Screen.MENU, Screen.UNKNOWN):
                return None
            if frame.screen is Screen.LOOT:
                # The Open All decision came from an unobscured refund frame.
                # Replay rejects images captured before the click.
                if frame.reading is not None and frame.reading.recognized:
                    self.completed_rolls += 1
                return self.check_result(frame, now)
        return self.stop(f'Unexpected {frame.screen.name.lower()} screen during {self.phase.name.lower()}.')

    def check_result(self, frame: Observation, now: float) -> Action | None:
        self.latest_result = frame.reading
        reading = self.latest_result
        if reading is None or not reading.recognized:
            return self.stop('Current relic result is unreadable.')
        missing = [name for name, minimum, count in zip(
            DIVINE_NAMES, self.minimums, reading.counts, strict=True
        ) if minimum > 0 and count is None]
        if missing:
            return self.stop(f'Required divine count unreadable or missing: {", ".join(missing)}.')
        if reading.matches(self.minimums):
            return self.stop('All minimums met.')
        if self.limit_reached():
            return self.stop('Session roll limit reached.')
        self.purchase_controls_requested = False
        return self.advance(Phase.MENU, now, Action.DISMISS_RESULT)

    def dispatch_payment(self, click) -> None:
        if self.limit_reached():
            raise MouseDownNotSent('Session roll limit reached.')
        self.started_rolls += 1
        try:
            click()
        except MouseDownNotSent as error:
            self.started_rolls -= 1
            self.stop(str(error))
            raise
        except Exception as error:
            message = f'Confirmation click outcome unclear. Session stopped. {error}'
            self.stop(message)
            raise RuntimeError(message) from error
