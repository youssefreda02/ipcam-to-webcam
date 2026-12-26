"""Which camera feeds the webcams: one small rule, no timers of its own.

There are at most two sources: `chosen` (the user's last button) and `other` (the
last one that worked). Each has a worker that retries for ever and reports only
three times: its last good frame, since when good frames have come without a gap
over GAP seconds, and its last bright (not black) frame. (Black or no picture is
no good frame; a dark picture from a camera that has worked before still counts
as good, but never beats a bright picture from the other camera.)

Every 200 ms the window asks decide() who is shown, and other_should_run()
whether the `other` worker is needed. Both are pure functions of their inputs.
"""
from __future__ import annotations

from dataclasses import dataclass

GAP = 1.0            # good frames further apart than this break a steady run
STEADY = 2.0         # chosen is shown once its good frames have been steady this long
RECENT = 2.0         # other is shown when it had a good frame this recently
BRIGHT = 2.0         # "has a bright picture": a not-black frame this recently
OTHER_STOP = 60.0    # chosen shown and steady this long: the other worker may stop
OTHER_RESTART = 5.0  # chosen without a good (or bright) frame this long: the other worker starts again


@dataclass(frozen=True)
class Seen:
    """What a worker reports. Times are seconds on one clock; 0 = never / not now."""
    last_good: float = 0.0
    good_since: float = 0.0
    last_bright: float = 0.0


def steady(s: Seen | None, now: float) -> float:
    """How long good frames have been coming without a gap over GAP (0 if not now)."""
    if s is None or not s.good_since or not s.last_good or now - s.last_good > GAP:
        return 0.0
    return max(0.0, now - s.good_since)


def recent(s: Seen | None, now: float) -> bool:
    return s is not None and s.last_good > 0 and now - s.last_good <= RECENT


def bright(s: Seen | None, now: float) -> bool:
    return s is not None and s.last_bright > 0 and now - s.last_bright <= BRIGHT


def decide(now: float, chosen: Seen | None, other: Seen | None, showing: str | None) -> tuple[str | None, str]:
    """Who is shown ("chosen", "other" or None) and why:
    chosen, when it has been steady for STEADY seconds and is not a black picture
    against a bright other; otherwise other, when it had a good frame in the last
    RECENT seconds; otherwise keep what is shown."""
    if steady(chosen, now) >= STEADY and (bright(chosen, now) or not bright(other, now)):
        return "chosen", "chosen-ok"
    if recent(other, now):
        return "other", "chosen-not-ready"
    return showing, "no-picture"


def other_should_run(now: float, chosen: Seen | None, showing: str | None, shown_since: float,
                     running: bool) -> bool:
    """The other worker keeps running until chosen has been shown and steady for
    OTHER_STOP seconds; it starts again when chosen has given no good frame, or no
    bright frame, for OTHER_RESTART seconds. Otherwise it stays as it is."""
    if chosen is None or not chosen.last_good or now - chosen.last_good >= OTHER_RESTART:
        return True
    if not chosen.last_bright or now - chosen.last_bright >= OTHER_RESTART:
        return True
    if showing == "chosen" and shown_since and now - shown_since >= OTHER_STOP and \
            steady(chosen, now) >= OTHER_STOP:
        return False
    return running
