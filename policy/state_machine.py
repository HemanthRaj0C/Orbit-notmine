"""
policy/state_machine.py
───────────────────────
Per-app throttle lifecycle with hysteresis.

The PolicyEngine produces one *vote* per app per cycle.  This class turns the
stream of votes into stable transitions so an app is not throttled/released
every other cycle (and the user is not spammed with notifications):

    NORMAL ──(throttle_votes consecutive "throttle")──▶ THROTTLED
    THROTTLED ──(release_votes consecutive "allow")──▶ NORMAL
    THROTTLED ──("release": foreground/audio/protected/override)──▶ NORMAL  (immediately)
    "hold" (low confidence) keeps the current state and resets nothing.

New throttles are suppressed while `blocked_until` is in the future
(e.g. the grace period after suspend/resume).

State is keyed by the app identity key (not PID), and entries for apps that
disappeared are pruned with `forget_missing()`, so memory stays bounded and a
reused PID can never inherit another app's state.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

NORMAL = "normal"
THROTTLED = "throttled"


@dataclass
class AppState:
    state: str = NORMAL
    throttle_streak: int = 0
    allow_streak: int = 0
    since: float = field(default_factory=time.monotonic)


class ThrottleStateMachine:
    def __init__(self, throttle_votes: int = 3, release_votes: int = 2) -> None:
        self.throttle_votes = max(1, int(throttle_votes))
        self.release_votes = max(1, int(release_votes))
        self._apps: dict[str, AppState] = {}
        self.blocked_until: float = 0.0          # monotonic time

    def configure(self, throttle_votes: int, release_votes: int) -> None:
        self.throttle_votes = max(1, int(throttle_votes))
        self.release_votes = max(1, int(release_votes))

    def state(self, key: str) -> str:
        st = self._apps.get(key)
        return st.state if st else NORMAL

    def throttled(self) -> list[str]:
        return [k for k, s in self._apps.items() if s.state == THROTTLED]

    def block_new_throttles(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    def observe(self, key: str, vote: str) -> str | None:
        """
        Feed one vote. Returns "throttle" / "release" when a transition should
        be executed now, else None.
        """
        st = self._apps.setdefault(key, AppState())
        if vote == "throttle":
            st.throttle_streak += 1
            st.allow_streak = 0
        elif vote == "allow":
            st.allow_streak += 1
            st.throttle_streak = 0
        elif vote == "release":
            st.allow_streak = self.release_votes
            st.throttle_streak = 0
        # "hold": leave streaks untouched

        if st.state == NORMAL:
            if (st.throttle_streak >= self.throttle_votes
                    and time.monotonic() >= self.blocked_until):
                return "throttle"
            return None
        # THROTTLED
        if vote == "release" or st.allow_streak >= self.release_votes:
            return "release"
        return None

    def commit(self, key: str, transition: str) -> None:
        """Record that a transition was executed successfully."""
        st = self._apps.setdefault(key, AppState())
        st.state = THROTTLED if transition == "throttle" else NORMAL
        st.since = time.monotonic()
        st.throttle_streak = 0
        st.allow_streak = 0

    def mark_throttled(self, key: str) -> None:
        self.commit(key, "throttle")

    def forget_missing(self, present: set[str]) -> list[str]:
        """Drop state for apps that no longer exist; returns throttled keys that vanished."""
        gone = [k for k in self._apps if k not in present]
        vanished_throttled = [k for k in gone if self._apps[k].state == THROTTLED]
        for k in gone:
            del self._apps[k]
        return vanished_throttled

    def reset(self) -> None:
        self._apps.clear()
