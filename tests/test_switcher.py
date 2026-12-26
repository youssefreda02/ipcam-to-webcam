"""The switching rule (app/switcher.py) as a table of cases on a simulated clock.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.environ.get("IPCAM_APP_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from switcher import OTHER_RESTART, OTHER_STOP, Seen, decide, other_should_run, steady  # noqa: E402

DT = 0.2            # the window asks every 200 ms
FPS = 30


class Source:
    """A simulated camera worker: good frames at 30 fps whenever alive(t) is True;
    a worker that is (re)started needs `start_delay` seconds before its first frame."""

    def __init__(self, alive, start_delay=0.5):
        self.alive, self.start_delay = alive, start_delay
        self.running_since = None
        self.last_good = self.good_since = 0.0

    def start(self, t):
        if self.running_since is None:
            self.running_since = t
            self.last_good = self.good_since = 0.0

    def stop(self):
        self.running_since = None

    def advance(self, t0, t1):
        if self.running_since is None:
            return
        t = t0
        while t < t1:
            t += 1.0 / FPS
            if t - self.running_since >= self.start_delay and self.alive(t):
                if not self.good_since or t - self.last_good > 1.0:
                    self.good_since = t
                self.last_good = t

    def seen(self):
        return Seen(self.last_good, self.good_since) if self.running_since is not None else None


def run(chosen_alive, other_alive, secs, showing=None, other_running=True):
    """Simulates the window's 200 ms loop. Returns [(t, shown, other worker running)]."""
    c, o = Source(chosen_alive), Source(other_alive)
    c.start(0.0)
    if other_running:
        o.start(0.0)
    shown_since, out, t = (0.0 if showing else 0.0), [], 0.0
    while t < secs:
        c.advance(t, t + DT)
        o.advance(t, t + DT)
        t = round(t + DT, 6)
        who, _ = decide(t, c.seen(), o.seen(), showing)
        if who != showing:
            showing, shown_since = who, t
        if other_should_run(t, c.seen(), showing, shown_since, o.running_since is not None):
            o.start(t)
        elif showing != "other":
            o.stop()
        out.append((t, showing, o.running_since is not None))
    return out


def shown_at(trace, t):
    return min(trace, key=lambda r: abs(r[0] - t))[1]


def never(trace, who, t0=0.0, t1=1e9):
    return all(s != who for t, s, _ in trace if t0 <= t <= t1)


class TestDecideTable(unittest.TestCase):
    def test_table(self):
        T = 100.0
        steady3 = Seen(T - 0.03, T - 3.0)       # good frames for 3 s up to now
        young = Seen(T - 0.03, T - 1.0)         # good, but only for 1 s
        stalled = Seen(T - 1.5, T - 10.0)       # last good frame 1.5 s ago
        dead = Seen(T - 30.0, T - 40.0)
        never_seen = Seen()
        cases = [
            # chosen,     other,      showing,  -> who
            (steady3,     steady3,    "other",  "chosen"),   # chosen steady 2 s: chosen
            (young,       steady3,    "other",  "other"),    # chosen not steady yet: other
            (young,       None,       None,     None),       # nothing steady, no other: keep (nothing)
            (stalled,     steady3,    "chosen", "other"),    # chosen stalls: other if it is good
            (stalled,     stalled,    "chosen", "other"),    # other's last good frame 1.5 s ago is recent
            (dead,        dead,       "chosen", "chosen"),   # both dead: keep what is shown
            (dead,        dead,       "other",  "other"),
            (never_seen,  never_seen, None,     None),
            (never_seen,  steady3,    None,     "other"),    # restart with chosen missing
            (None,        steady3,    None,     "other"),
            (steady3,     None,       None,     "chosen"),
        ]
        for chosen, other, showing, want in cases:
            with self.subTest(chosen=chosen, other=other, showing=showing):
                self.assertEqual(decide(T, chosen, other, showing)[0], want)

    def test_steady_needs_no_gap_over_one_second(self):
        self.assertEqual(steady(Seen(9.0, 5.0), 10.5), 0.0)      # last good 1.5 s ago
        self.assertAlmostEqual(steady(Seen(10.0, 5.0), 10.5), 5.5)
        self.assertEqual(steady(None, 10.0), 0.0)

    def test_other_worker_rule(self):
        T = 1000.0
        long_steady = Seen(T - 0.03, T - OTHER_STOP - 5)
        self.assertFalse(other_should_run(T, long_steady, "chosen", T - OTHER_STOP - 1, True))
        self.assertTrue(other_should_run(T, long_steady, "chosen", T - 10, True))     # not shown 60 s yet
        self.assertTrue(other_should_run(T, long_steady, "other", T - OTHER_STOP - 1, True))
        quiet = Seen(T - OTHER_RESTART - 0.1, T - 100)
        self.assertTrue(other_should_run(T, quiet, "chosen", T - 100, False))          # chosen quiet 5 s: start
        self.assertFalse(other_should_run(T, Seen(T - 1, T - 100), "chosen", T - 100, False))  # stays stopped
        self.assertTrue(other_should_run(T, Seen(), None, 0.0, False))                 # chosen never good
        self.assertTrue(other_should_run(T, None, None, 0.0, False))


class TestScenarios(unittest.TestCase):
    def test_wifi_stalls_3s_while_a_new_camera_is_tried(self):
        wifi = lambda t: not (10 <= t < 13)          # noqa: E731
        trace = run(lambda t: False, wifi, 20, showing="other")
        self.assertTrue(never(trace, "chosen"))
        self.assertTrue(all(s == "other" for _, s, _ in trace), "the Wi-Fi picture is kept through its stall")

    def test_new_camera_gives_10_frames_and_dies(self):
        trace = run(lambda t: 5.0 <= t < 5.0 + 10 / FPS, lambda t: True, 15, showing="other")
        self.assertTrue(never(trace, "chosen"))

    def test_new_camera_works_3s_then_dies(self):
        trace = run(lambda t: 5.0 <= t < 8.0, lambda t: True, 15, showing="other")
        self.assertEqual(shown_at(trace, 7.8), "chosen")
        self.assertEqual(shown_at(trace, 9.6), "other", "back to the camera that works within ~1.5 s")

    def test_both_dead_then_other_comes_back(self):
        trace = run(lambda t: t < 5, lambda t: t < 5 or t >= 20, 30)
        self.assertEqual(shown_at(trace, 4.0), "chosen")
        self.assertTrue(all(s is not None for t, s, _ in trace if 5 < t < 20), "the last picture is kept, never nothing")
        self.assertEqual(len({s for t, s, _ in trace if 8 < t < 20}), 1, "no switching back and forth while both are dead")
        self.assertEqual(shown_at(trace, 21.5), "other")

    def test_both_dead_then_chosen_comes_back(self):
        trace = run(lambda t: t < 5 or t >= 20, lambda t: t < 5, 30)
        self.assertTrue(all(s is not None for t, s, _ in trace if 5 < t < 20))
        self.assertEqual(len({s for t, s, _ in trace if 8 < t < 20}), 1)
        self.assertEqual(shown_at(trace, 23.5), "chosen")

    def test_chosen_dies_after_an_hour(self):
        trace = run(lambda t: t < 3600, lambda t: True, 3630)
        self.assertEqual(shown_at(trace, 3599), "chosen")
        self.assertFalse(trace[int(3000 / DT)][2], "the other worker rests while chosen is steady")
        self.assertTrue(any(s == "other" for t, s, _ in trace if 3600 < t < 3610),
                        "other starts again and is shown within seconds")

    def test_pc_restart_with_chosen_missing(self):
        trace = run(lambda t: False, lambda t: True, 10)
        self.assertEqual(shown_at(trace, 2.0), "other")
        self.assertTrue(all(running for _, _, running in trace), "other keeps running while chosen is missing")

    def test_pc_restart_chosen_comes_back_later(self):
        trace = run(lambda t: t >= 30, lambda t: True, 40)
        self.assertEqual(shown_at(trace, 20.0), "other")
        self.assertEqual(shown_at(trace, 33.5), "chosen")


if __name__ == "__main__":
    unittest.main()
