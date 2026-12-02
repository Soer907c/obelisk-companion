import json
import threading
import time
from datetime import datetime
from .model import Observation, Statistics, FightTracker, compact
from .vision import MENU_COOLDOWN_REGION, ViewportError, Vision
from core.windows import Desktop, keep_awake, wait_for_game_focus
from core.storage import RUNTIME

class Recovery:
    def __init__(self, expected, now, timeout):
        self.expected = expected
        self.started = now
        self.timeout = timeout
        self.attempt = 0
        self.shortcut_attempt = 0
        self.shortcut_dimmed = False
        self.menu_seen = False
        self.cooldown = None
        self.fight_resumed = None

    def menu_progress(self, seconds, ready_frames):
        self.menu_seen = True
        falling = (seconds is not None and seconds > 0
                   and self.cooldown is not None and seconds < self.cooldown)
        if seconds is not None and seconds > 0 and (self.cooldown is None or falling):
            self.cooldown = seconds
        return falling or ready_frames >= 2


class Runner:
    def __init__(self, events):
        self.events = events
        self.desktop = Desktop()
        self.thread = None
        self.cancel = threading.Event()
        self.vision = None
        self.stats = Statistics()
        self.heartbeat = 0
        self.stop_reason = 'Stopped'
        self.logfile = None
        self.watchdog = None

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def log(self, message, **data):
        timestamp = datetime.now().strftime('%H:%M:%S')
        self.events.put(('log', (timestamp, message)))
        if self.logfile:
            with self.logfile.open('a', encoding='utf-8') as file:
                file.write(json.dumps({'time': datetime.now().isoformat(), 'message': message,
                                       **data}, default=str, ensure_ascii=False) + '\n')

    def stop(self, reason='Stopped by you'):
        self.stop_reason = reason
        self.cancel.set()
        self.desktop.abort.set()
        self.desktop.release()

    def start(self, settings, *, game_title=None):
        if self.running:
            return
        self.cancel.clear()
        self.desktop.abort.clear()
        self.stop_reason = 'Stopped'
        self.stats = Statistics()
        self.thread = threading.Thread(target=self._run, args=(settings, game_title), daemon=True)
        self.thread.start()

    def _watchdog(self):
        while not self.cancel.wait(.03):
            if self.desktop.held and (not self.desktop.foreground() or time.monotonic()-self.heartbeat > 6):
                self.stop('Mouse released: lost focus or screen capture stalled')
                return

    def _can_send_input(self, deadline):
        if self.cancel.is_set() or self.desktop.abort.is_set():
            return False
        if time.monotonic() >= deadline:
            self.stop('Maximum run time reached')
            return False
        if not self.desktop.foreground():
            self.stop('The game lost focus. Mouse released; restart when ready.')
            return False
        return True

    def _run(self, settings, game_title=None):
        image = None
        tracker = None
        try:
            RUNTIME.mkdir(parents=True, exist_ok=True)
            self.logfile = RUNTIME / ('session-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.jsonl')
            self.events.put(('status', ('PREPARING', 'Loading local screen recognition…')))
            if game_title is None and not self.cancel.is_set():
                game_title = self.desktop.find()
                self.desktop.focus()
            if not wait_for_game_focus(self.desktop, self.cancel.is_set):
                return
            self.log('Connected to the game', title=game_title)
            if self.vision is None:
                self.vision = Vision()
            self.watchdog = threading.Thread(target=self._watchdog, daemon=True)
            self.watchdog.start()
            keep_awake(True)
            started = time.monotonic()
            deadline = started + settings.hours * 3600
            self.desktop.allow_press = lambda: self._can_send_input(deadline)
            prior_scene = None
            recovery = None
            baseline_level = None
            remaining_hp = None
            session_hp = None
            fight_start_hp = None
            last_dps = None
            last_total = None
            finished = False
            last_log = 0
            ready_frames = 0
            while not self.cancel.is_set():
                now = time.monotonic()
                if now >= deadline:
                    self.stop('Maximum run time reached')
                    break
                self.heartbeat = now
                image = self.desktop.capture()
                try:
                    obs, preview = self.vision.observe(image)
                except ViewportError as exc:
                    self.desktop.release()
                    obs, preview = Observation(raw={'viewport_error': str(exc)}), image
                now = time.monotonic()
                self.heartbeat = now
                if self.cancel.is_set():
                    break
                if now >= deadline:
                    self.stop('Maximum run time reached')
                    break
                if obs.scene != prior_scene:
                    self.log('Screen: ' + obs.scene)
                    prior_scene = obs.scene
                    image.save(RUNTIME / ('latest-' + obs.scene + '.png'))
                new_level = False
                if obs.level is not None:
                    if baseline_level is None:
                        baseline_level = obs.level
                        new_level = True
                    elif obs.level > baseline_level:
                        if settings.stop_on_victory:
                            self.stop('Obelisk defeated — target reached')
                            break
                        baseline_level = obs.level
                        self.stats.damages.clear()
                        remaining_hp = session_hp = None
                if obs.hp is not None and obs.scene == 'menu':
                    remaining_hp = obs.hp
                    if session_hp is None:
                        session_hp = obs.hp
                if obs.scene == 'fight':
                    if tracker is None:
                        last_dps = last_total = None
                    if obs.dps is not None:
                        last_dps = obs.dps
                    if tracker is not None:
                        last_total = tracker.peak
                if obs.scene == 'fight' and fight_start_hp is not None and last_total is not None:
                    # The white HP text on its red bar is unreliable. Use menu HP minus
                    # this fight's damage instead, and mark the display approximate.
                    if 0 <= last_total <= fight_start_hp:
                        remaining_hp = fight_start_hp - last_total
                fights, eta = self.stats.estimate(remaining_hp)
                self.events.put(('metrics', {
                    'attempts': self.stats.attempts, 'hp': ('~' if obs.scene == 'fight' else '') + compact(remaining_hp),
                    'dps': compact(last_dps), 'total': compact(last_total), 'seconds': obs.seconds,
                    'fights': fights, 'eta': eta, 'elapsed': now-started,
                    'progress': float(1-remaining_hp/session_hp) if session_hp and remaining_hp is not None else 0,
                    'scene': obs.scene, 'raw': obs.raw,
                }))
                self.events.put(('preview', preview))
                if now-last_log > 5:
                    self.log('Screen reading', scene=obs.scene, raw=obs.raw, hp=obs.hp,
                             dps=obs.dps, total=obs.total, seconds=obs.seconds)
                    last_log = now
                    image.save(RUNTIME / 'latest-screen.png')
                if settings.monitor_only:
                    self.events.put(('status', ('OBSERVING', 'Reading the game. No clicks are being sent.')))
                    self.cancel.wait(.7)
                    continue
                scene = obs.scene
                ready_frames = ready_frames + 1 if scene == 'menu' and obs.seconds == 0 else 0
                if scene == 'unknown' or (tracker is not None and not finished and scene != 'fight'):
                    self.desktop.release()
                    if tracker is not None:
                        tracker.interrupt()
                    if recovery is None:
                        expected = 'fight progress' if tracker is not None and not finished else 'recognized screen'
                        recovery = Recovery(expected, now, settings.unknown_seconds)
                elif scene == 'menu' and obs.seconds is None and recovery is None:
                    recovery = Recovery('Obelisk menu', now, settings.unknown_seconds)

                if recovery is not None:
                    attempt = 1 + int((now - recovery.started) / recovery.timeout)
                    if attempt > 3:
                        self.log('Recovery exhausted', attempts=3, expected=recovery.expected,
                                 scene=scene, raw=obs.raw, capture_size=image.size,
                                 viewport=obs.viewport)
                        if scene == 'menu' and obs.seconds is None:
                            self.log('Cooldown unreadable', raw=obs.raw.get('cooldown'),
                                     unreadable_seconds=now-recovery.started,
                                     capture_size=image.size, viewport=obs.viewport,
                                     normalized_region=MENU_COOLDOWN_REGION)
                            raise RuntimeError('Cooldown could not be read reliably.')
                        raise RuntimeError(f'Recovery failed after three attempts: expected {recovery.expected}, '
                                           f'observed {scene if scene != "unknown" else "unrecognized screen"}.')
                    if attempt != recovery.attempt:
                        recovery.attempt = attempt
                        self.log('Recovery attempt', attempt=attempt, expected=recovery.expected,
                                 scene=scene, raw=obs.raw)
                    self.events.put(('status', ('RECOVERING', f'{attempt}/3 - waiting for {recovery.expected}.')))
                    expected = recovery.expected
                    if expected == 'recognized screen' and scene in ('navigation', 'menu'):
                        recovery.expected = expected = 'Obelisk menu'
                    elif expected == 'fight progress' and scene == 'menu' and new_level:
                        recovery.expected = expected = 'Obelisk menu'
                    if expected == 'Obelisk menu' and scene in ('fight', 'return') and recovery.shortcut_attempt:
                        raise RuntimeError('The Obelisk menu was not confirmed after clicking the shortcut.')
                    confirmed = (
                        (expected == 'Obelisk menu' and scene == 'menu'
                         and recovery.menu_progress(obs.seconds, ready_frames))
                        or (expected in ('fight screen', 'recognized screen') and scene == 'fight')
                        or (expected == 'return screen' and scene == 'return')
                        or (expected == 'mine screen' and scene == 'navigation')
                        or (expected == 'recognized screen' and scene == 'return')
                    )
                    if confirmed:
                        self.log('Recovery confirmed', expected=expected, scene=scene)
                        recovery = None
                    elif not ((expected == 'Obelisk menu' and scene == 'navigation')
                              or (expected == 'fight progress' and scene == 'fight')):
                        self.desktop.release()
                        self.cancel.wait(.45)
                        continue

                if obs.scene == 'fight':
                    if tracker is None:
                        tracker = FightTracker(now)
                        fight_start_hp = remaining_hp
                        self.stats.started(now)
                        finished = False
                        self.log('Fight started')
                    tracker.update(obs, now)
                    resumed = None
                    if recovery is not None:
                        if recovery.fight_resumed is None:
                            recovery.fight_resumed = now
                        resumed = recovery.fight_resumed
                    if recovery is not None and (tracker.last_progress == now or tracker.zero_frames >= 2):
                        self.log('Recovery confirmed', expected=recovery.expected, scene=scene)
                        recovery = None
                    if tracker.zero_frames >= 2:
                        self.desktop.release()
                        if not finished:
                            self.stats.finished(tracker.peak)
                            self.log('Fight finished', damage=tracker.peak, attempts=self.stats.attempts)
                            finished = True
                        if settings.max_attempts and self.stats.attempts >= settings.max_attempts:
                            self.stop('Fight limit reached')
                            break
                        self.events.put(('status', ('FIGHT FINISHED', 'Opening the return menu.')))
                        if self._can_send_input(deadline):
                            self.desktop.click(obs.targets['exit'], obs.viewport)
                            recovery = Recovery('return screen', now, settings.unknown_seconds)
                    elif obs.seconds == 0:
                        self.desktop.release()
                    else:
                        # An unreadable timer is tolerated briefly while tracking actual damage.
                        last_chance = max(tracker.last_progress, tracker.retry_at or 0, resumed or 0)
                        if now-last_chance > settings.stall_seconds:
                            self.desktop.release()
                            exhausted = (tracker.retry_at is not None
                                         or now-tracker.last_read > settings.unknown_seconds)
                            self.log('Damage stall' if exhausted else 'Retrying the mouse hold once',
                                     raw_total=obs.raw.get('total'), parsed_total=obs.total,
                                     accepted_peak=tracker.peak, seconds_since_progress=now-tracker.last_progress)
                            if exhausted:
                                raise RuntimeError('No confirmed damage progress. Mouse hold stopped.')
                            tracker.retry_at = now
                            self.cancel.wait(.2)
                            continue
                        if self._can_send_input(deadline):
                            self.desktop.hold(obs.targets['hold'], obs.viewport)
                        if recovery is None:
                            self.events.put(('status', ('FIGHTING', 'Holding on the obelisk and tracking damage.')))
                    if now-tracker.started > 600:
                        raise RuntimeError('Fight screen did not finish within 10 minutes.')
                else:
                    self.desktop.release()
                    if obs.scene == 'return':
                        self.events.put(('status', ('RETURNING', 'Returning to the mines.')))
                        if self._can_send_input(deadline):
                            self.desktop.click(obs.targets['return'], obs.viewport)
                            recovery = Recovery('mine screen', now, settings.unknown_seconds)
                    elif obs.scene == 'navigation':
                        tracker = None
                        fight_start_hp = None
                        if recovery is None:
                            self.events.put(('status', ('NAVIGATING', 'Opening the Obelisk menu.')))
                            recovery = Recovery('Obelisk menu', now, settings.unknown_seconds)
                            recovery.attempt = 1
                        if (recovery.shortcut_attempt < recovery.attempt
                            and not recovery.menu_seen
                            and (not recovery.shortcut_attempt
                                 or (recovery.shortcut_dimmed and not obs.shortcut_dimmed))
                            and self._can_send_input(deadline)):
                            self.desktop.click(obs.targets['shortcut'], obs.viewport)
                            if self.cancel.is_set():
                                break
                            recovery.shortcut_attempt = recovery.attempt
                            recovery.shortcut_dimmed = obs.shortcut_dimmed
                            self.log('Shortcut dispatched', attempt=recovery.attempt,
                                     dimmed=obs.shortcut_dimmed)
                    elif obs.scene == 'menu':
                        tracker = None
                        fight_start_hp = None
                        if settings.max_attempts and self.stats.attempts >= settings.max_attempts:
                            self.stop('Fight limit reached')
                            break
                        self.events.put(('status', ('WAITING', 'Reading the cooldown before the next fight.')))
                        if ready_frames >= 2:
                            if baseline_level is None:
                                raise RuntimeError('Obelisk level could not be read. Unknown target not started.')
                            if self._can_send_input(deadline):
                                self.desktop.click(obs.targets['attack'], obs.viewport)
                                recovery = Recovery('fight screen', now, settings.unknown_seconds)
                                ready_frames = 0
                self.cancel.wait(.45)
        except Exception as exc:
            if not self.cancel.is_set():
                self.stop_reason = str(exc)
                self.events.put(('status', ('NEEDS ATTENTION', str(exc))))
            try:
                self.log('Stopped on error', error=str(exc))
                if image is not None:
                    image.save(RUNTIME / 'latest-error.png')
                    image.save(self.logfile.with_suffix('.png'))
            except Exception:
                pass
        finally:
            self.cancel.set()
            self.desktop.abort.set()
            self.desktop.allow_press = None
            try:
                self.desktop.release()
            finally:
                keep_awake(False)
            if self.watchdog and self.watchdog is not threading.current_thread():
                self.watchdog.join(timeout=1)
            try:
                self.log('Session stopped', reason=self.stop_reason, attempts=self.stats.attempts)
            except OSError:
                pass
            self.events.put(('stopped', self.stop_reason))

