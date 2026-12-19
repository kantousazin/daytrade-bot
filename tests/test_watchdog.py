"""Watchdog monitoring core tests: observation -> detection -> p5 KillSwitch,
30s HALT bound, monotonicity, orphan-zero fault injection, JSON round-trip."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import ast
import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from daytrade_bot.p5_safety_priority import KillLevel, KillSwitch, OrderKind
from daytrade_bot.watchdog import (
    FAULT_DELAYED_FILL, FAULT_DISCONNECT, FAULT_HTTP_429, FAULT_SCENARIOS,
    HALT_DEADLINE_SECONDS, REASON_DELAYED_FILL, REASON_DISCONNECTED,
    REASON_HEARTBEAT_STALE, REASON_ORPHAN_ORDER, REASON_RATE_LIMITED,
    OpenOrder, Watchdog, WatchdogConfig, WatchdogObservation, WatchdogResult,
    run_all_fault_scenarios, run_fault_scenario,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 9, 9, 30, 0, tzinfo=JST)
MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "daytrade_bot" / "watchdog.py"


def cfg(poll=5, delayed=60, hb=30):
    return WatchdogConfig(
        poll_interval_seconds=poll,
        delayed_fill_threshold_seconds=delayed,
        heartbeat_timeout_seconds=hb,
    )


def sec(s):
    return T0 + timedelta(seconds=s)


def obs(now=None, connected=True, hb=None, intents=("I1",), orders=None,
        status=None, rate_limited=False):
    now = sec(100) if now is None else now
    if orders is None:
        orders = (OpenOrder("O1", now - timedelta(seconds=1), "7203", "I1"),)
    return WatchdogObservation(
        observed_at=now,
        connected=connected,
        last_heartbeat_at=now if hb is None else hb,
        wal_intent_ids=intents,
        open_orders=orders,
        last_http_status=status,
        rate_limited=rate_limited,
    )


def run(observation, config=None, ks=None):
    ks = ks or KillSwitch()
    return Watchdog(config or cfg(), ks).evaluate(observation), ks


class TestHealthyAndSingleFaults(unittest.TestCase):
    def test_healthy_trips_nothing(self):
        # Regression: red if a healthy snapshot emits any reason or engages the switch.
        r, ks = run(obs(status=200))
        self.assertEqual(r.reason_codes, ())
        self.assertFalse(r.tripped)
        self.assertIs(r.tripped_level, KillLevel.NONE)
        self.assertIs(ks.level, KillLevel.NONE)
        self.assertEqual(ks.engage_history, ())

    def test_disconnect_is_entry_halt(self):
        # Regression: red if disconnect is ignored or escalated beyond L1.
        r, ks = run(obs(connected=False))
        self.assertEqual(r.reason_codes, (REASON_DISCONNECTED,))
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)

    def test_http_429_and_rate_limited_flag_are_entry_halt(self):
        # Regression: red if either the 429 status or the explicit flag fails to trip L1.
        for o in (obs(status=429), obs(rate_limited=True)):
            r, ks = run(o)
            self.assertEqual(r.reason_codes, (REASON_RATE_LIMITED,))
            self.assertIs(ks.level, KillLevel.ENTRY_HALT)

    def test_other_http_errors_are_not_rate_limit(self):
        # Regression: red if any non-429 status is mistaken for rate limiting.
        r, _ = run(obs(status=500))
        self.assertNotIn(REASON_RATE_LIMITED, r.reason_codes)

    def test_stale_heartbeat_entry_halt_and_exact_timeout_alive(self):
        # Regression: red if the boundary differs from X-5 (exactly-at-timeout must be alive).
        now = sec(100)
        r, _ = run(obs(now=now, hb=now - timedelta(seconds=30)))
        self.assertNotIn(REASON_HEARTBEAT_STALE, r.reason_codes)
        self.assertEqual(r.heartbeat_age_seconds, 30.0)
        r, ks = run(obs(now=now, hb=now - timedelta(seconds=30.001)))
        self.assertEqual(r.reason_codes, (REASON_HEARTBEAT_STALE,))
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)

    def test_never_received_heartbeat_is_stale(self):
        # Regression: red if a missing heartbeat is treated as alive (must be fail-closed).
        o = WatchdogObservation(sec(100), True, None, ("I1",), ())
        r, _ = run(o)
        self.assertEqual(r.reason_codes, (REASON_HEARTBEAT_STALE,))

    def test_delayed_fill_lists_ids_and_exact_threshold_ok(self):
        # Regression: red if the delayed boundary is >= instead of >, or IDs are lost.
        now = sec(100)
        orders = (
            OpenOrder("O1", now - timedelta(seconds=60), "7203", "I1"),
            OpenOrder("O2", now - timedelta(seconds=61), "6758", "I2"),
            OpenOrder("O3", now - timedelta(seconds=90), "9984", "I3"),
        )
        r, ks = run(obs(now=now, intents=("I1", "I2", "I3"), orders=orders))
        self.assertEqual(r.reason_codes, (REASON_DELAYED_FILL,))
        self.assertEqual(r.delayed_order_ids, ("O2", "O3"))
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)
        r, ks = run(obs(now=now, orders=orders[:1]))
        self.assertEqual(r.reason_codes, ())
        self.assertIs(ks.level, KillLevel.NONE)

    def test_orphan_missing_and_unknown_intent_hard_stop(self):
        # Regression: red if an order without intent or with an intent absent from WAL
        # is not treated as orphan / HARD_STOP (fatal per PLAN).
        now = sec(100)
        orders = (
            OpenOrder("O1", now, "7203", "I1"),
            OpenOrder("O2", now, "6758", None),
            OpenOrder("O3", now, "9984", "I_UNKNOWN"),
        )
        r, ks = run(obs(now=now, orders=orders))
        self.assertEqual(r.reason_codes, (REASON_ORPHAN_ORDER,))
        self.assertEqual(r.orphan_order_ids, ("O2", "O3"))
        self.assertIs(r.tripped_level, KillLevel.HARD_STOP)
        self.assertIs(ks.level, KillLevel.HARD_STOP)


class TestMultipleFaults(unittest.TestCase):
    def test_all_reason_codes_collected_and_max_level(self):
        # Regression: red if detection stops at the first fault or levels are not maxed.
        now = sec(100)
        orders = (
            OpenOrder("O1", now - timedelta(seconds=120), "7203", "I1"),
            OpenOrder("OX", now, "6758", None),
        )
        r, ks = run(obs(now=now, connected=False, status=429,
                        hb=now - timedelta(seconds=999), orders=orders))
        self.assertEqual(r.reason_codes, (
            REASON_ORPHAN_ORDER, REASON_DISCONNECTED, REASON_RATE_LIMITED,
            REASON_HEARTBEAT_STALE, REASON_DELAYED_FILL,
        ))
        self.assertIs(r.tripped_level, KillLevel.HARD_STOP)
        self.assertIs(ks.level, KillLevel.HARD_STOP)
        self.assertEqual(len(ks.engage_history), 5)

    def test_multiple_l1_faults_stay_l1(self):
        # Regression: red if two L1 faults are wrongly escalated to HARD_STOP.
        r, ks = run(obs(connected=False, status=429))
        self.assertEqual(r.reason_codes, (REASON_DISCONNECTED, REASON_RATE_LIMITED))
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)


class TestConfig(unittest.TestCase):
    def test_poll_interval_over_30_rejected_and_30_accepted(self):
        # Regression: red if a poll interval that makes 30s HALT impossible is accepted.
        with self.assertRaises(ValueError):
            cfg(poll=30.0001)
        c = cfg(poll=30)
        self.assertEqual(c.detection_latency_bound_seconds, 30.0)
        r, _ = run(obs(connected=False), config=c)
        self.assertEqual(r.detection_latency_bound_seconds, 30.0)
        self.assertTrue(r.within_halt_deadline)
        self.assertLessEqual(r.detection_latency_bound_seconds, HALT_DEADLINE_SECONDS)

    def test_invalid_numbers_rejected(self):
        # Regression: red if bool / NaN / inf / non-positive / str slip through.
        bad = (True, float("nan"), float("inf"), 0, -1, "5", None)
        for field in ("poll", "delayed", "hb"):
            for v in bad:
                with self.subTest(field=field, value=v), self.assertRaises(ValueError):
                    cfg(**{field: v})

    def test_thresholds_are_required(self):
        # Regression: red if production defaults get invented for thresholds.
        with self.assertRaises(TypeError):
            WatchdogConfig(poll_interval_seconds=5)  # type: ignore[call-arg]

    def test_config_frozen(self):
        # Regression: red if config can be mutated after validation.
        with self.assertRaises(FrozenInstanceError):
            cfg().poll_interval_seconds = 60  # type: ignore[misc]


class TestObservationValidation(unittest.TestCase):
    def test_naive_datetimes_rejected(self):
        # Regression: red if any naive timestamp is accepted.
        naive = datetime(2026, 12, 9, 9, 30)
        with self.assertRaises(ValueError):
            obs(now=naive)
        with self.assertRaises(ValueError):
            obs(hb=naive)
        with self.assertRaises(ValueError):
            OpenOrder("O1", naive, "7203", "I1")

    def test_future_timestamps_rejected(self):
        # Regression: red if a heartbeat / submitted_at after observed_at is accepted.
        now = sec(100)
        with self.assertRaises(ValueError):
            obs(now=now, hb=now + timedelta(seconds=1))
        with self.assertRaises(ValueError):
            obs(now=now, orders=(OpenOrder("O1", now + timedelta(seconds=1), "7203", "I1"),))

    def test_duplicates_and_empty_ids_rejected(self):
        # Regression: red if duplicate order/intent IDs or empty IDs are accepted.
        now = sec(100)
        o = OpenOrder("O1", now, "7203", "I1")
        with self.assertRaises(ValueError):
            obs(now=now, orders=(o, OpenOrder("O1", now, "6758", "I1")))
        with self.assertRaises(ValueError):
            obs(now=now, intents=("I1", "I1"))
        with self.assertRaises(ValueError):
            obs(now=now, intents=("",))
        for args in (("", now, "7203", "I1"), ("O1", now, "", "I1"), ("O1", now, "7203", " ")):
            with self.assertRaises(ValueError):
                OpenOrder(*args)

    def test_bad_flags_and_status_rejected(self):
        # Regression: red if non-bool flags or bogus HTTP statuses are accepted.
        with self.assertRaises(ValueError):
            obs(connected=1)
        with self.assertRaises(ValueError):
            obs(rate_limited="yes")
        for s in (True, 429.0, 99, 600, float("nan")):
            with self.subTest(status=s), self.assertRaises(ValueError):
                obs(status=s)

    def test_observed_at_backwards_rejected(self):
        # Regression: red if the watchdog accepts time going backwards.
        wd = Watchdog(cfg(), KillSwitch())
        wd.evaluate(obs(now=sec(100)))
        with self.assertRaises(ValueError):
            wd.evaluate(obs(now=sec(99)))


class TestMonotonicAndKillSwitch(unittest.TestCase):
    def test_healthy_after_trip_does_not_clear(self):
        # Regression: red if a later healthy observation downgrades/clears the switch.
        ks = KillSwitch()
        wd = Watchdog(cfg(), ks)
        wd.evaluate(obs(now=sec(100), connected=False))
        r = wd.evaluate(obs(now=sec(105)))
        self.assertEqual(r.reason_codes, ())
        self.assertIs(r.tripped_level, KillLevel.NONE)
        self.assertIs(r.switch_level, KillLevel.ENTRY_HALT)
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)

    def test_l1_then_orphan_escalates_to_l2_and_stays(self):
        # Regression: red if L1 -> orphan does not escalate, or L2 is later lowered.
        ks = KillSwitch()
        wd = Watchdog(cfg(), ks)
        wd.evaluate(obs(now=sec(100), status=429))
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)
        orphan = (OpenOrder("OX", sec(110), "7203", None),)
        r = wd.evaluate(obs(now=sec(110), orders=orphan))
        self.assertIs(r.switch_level, KillLevel.HARD_STOP)
        wd.evaluate(obs(now=sec(115), connected=False))
        wd.evaluate(obs(now=sec(120)))
        self.assertIs(ks.level, KillLevel.HARD_STOP)

    def test_l1_exit_like_passes_new_buy_blocked(self):
        # Regression: red if L1 blocks exits/cancels (would strand positions) or lets buys through.
        _, ks = run(obs(connected=False))
        self.assertFalse(ks.check(OrderKind.NEW_BUY).allowed)
        for k in (OrderKind.EXIT_SELL, OrderKind.ESCALATION_SELL, OrderKind.CANCEL):
            self.assertTrue(ks.check(k).allowed, k)

    def test_l2_blocks_everything(self):
        # Regression: red if any order kind is sendable under HARD_STOP.
        _, ks = run(obs(orders=(OpenOrder("OX", sec(100), "7203", None),)))
        for k in OrderKind:
            self.assertFalse(ks.check(k).allowed, k)

    def test_watchdog_has_no_order_or_release_callables(self):
        # Regression: red if someone adds submit/cancel/retry/release paths to the watchdog.
        forbidden = ("submit", "cancel", "retry", "resend", "send", "amend", "correct",
                     "release", "reset", "clear", "order")
        for name in dir(Watchdog):
            if name.startswith("__"):
                continue
            for word in forbidden:
                self.assertNotIn(word, name.lower(), name)

    def test_fault_tripped_in_same_evaluation(self):
        # Regression: red if a debounce/multi-poll confirmation delays the trip.
        wd = Watchdog(cfg(), KillSwitch())
        self.assertFalse(wd.evaluate(obs(now=sec(100))).tripped)
        r = wd.evaluate(obs(now=sec(105), connected=False))
        self.assertTrue(r.tripped)
        self.assertIs(wd.kill_switch.level, KillLevel.ENTRY_HALT)


class TestFaultInjection(unittest.TestCase):
    def test_scenarios_orphan_zero_no_actions_halt_within_30s(self):
        # Regression: red if any scenario creates orphans, submits/cancels/retries,
        # or fails to HALT within the 30s bound.
        for poll in (1, 5, 30):
            reports = run_all_fault_scenarios(cfg(poll=poll, delayed=120, hb=300), T0)
            self.assertEqual(tuple(r.scenario for r in reports), FAULT_SCENARIOS)
            for r in reports:
                with self.subTest(poll=poll, scenario=r.scenario):
                    self.assertEqual(r.orphan_count, 0)
                    self.assertEqual(r.orders_submitted_by_watchdog, 0)
                    self.assertEqual(r.cancels_by_watchdog, 0)
                    self.assertEqual(r.retries, 0)
                    self.assertTrue(r.expected_reason_detected)
                    self.assertIs(r.final_level, KillLevel.ENTRY_HALT)
                    self.assertTrue(r.halted_within_deadline)
                    self.assertLessEqual(r.halt_latency_seconds, poll)
                    self.assertLessEqual(r.halt_latency_seconds, HALT_DEADLINE_SECONDS)
                    json.dumps(r.to_dict())

    def test_scenario_specific_reasons(self):
        # Regression: red if a scenario trips on the wrong cause.
        c = cfg(poll=5, delayed=120, hb=300)
        expect = {
            FAULT_DISCONNECT: (REASON_DISCONNECTED,),
            FAULT_HTTP_429: (REASON_RATE_LIMITED,),
            FAULT_DELAYED_FILL: (REASON_DELAYED_FILL,),
        }
        for s, codes in expect.items():
            self.assertEqual(run_fault_scenario(s, c, T0).reason_codes, codes)

    def test_unknown_scenario_rejected(self):
        # Regression: red if an unknown scenario name silently passes.
        with self.assertRaises(ValueError):
            run_fault_scenario("network_partition", cfg(), T0)


class TestJsonRoundTrip(unittest.TestCase):
    def _sample_obs(self):
        now = sec(100)
        return obs(now=now, status=429, intents=("I1", "I2"), orders=(
            OpenOrder("O1", now - timedelta(seconds=5), "7203", "I1"),
            OpenOrder("O2", now - timedelta(seconds=7), "6758", None),
        ))

    def test_observation_result_config_round_trip(self):
        # Regression: red if any field is lost or altered through JSON.
        o = self._sample_obs()
        self.assertEqual(WatchdogObservation.from_dict(json.loads(json.dumps(o.to_dict()))), o)
        r, _ = run(o)
        self.assertEqual(WatchdogResult.from_dict(json.loads(json.dumps(r.to_dict()))), r)
        c = cfg()
        self.assertEqual(WatchdogConfig.from_dict(json.loads(json.dumps(c.to_dict()))), c)

    def test_malformed_dicts_rejected(self):
        # Regression: red if unknown/missing keys or bad values are accepted from files.
        d = self._sample_obs().to_dict()
        for mutate in (
            lambda x: x.update(extra=1),
            lambda x: x.pop("connected"),
            lambda x: x.update(observed_at="2026-12-09T09:30:00"),  # naive
            lambda x: x.update(observed_at="not-a-date"),
            lambda x: x.update(wal_intent_ids="I1"),
            lambda x: x["open_orders"][0].update(bogus=True),
            lambda x: x.update(connected="true"),
        ):
            bad = json.loads(json.dumps(d))
            mutate(bad)
            with self.assertRaises(ValueError):
                WatchdogObservation.from_dict(bad)
        with self.assertRaises(ValueError):
            WatchdogObservation.from_dict([d])
        r, _ = run(self._sample_obs())
        rd = r.to_dict()
        for mutate in (
            lambda x: x.update(tripped_level="NONE"),  # inconsistent with codes
            lambda x: x.update(switch_level="BOGUS"),
            lambda x: x.update(reason_codes=["made_up"]),
            lambda x: x.update(detection_latency_bound_seconds=31),
            lambda x: x.update(extra=1),
        ):
            bad = dict(rd)
            mutate(bad)
            with self.assertRaises(ValueError):
                WatchdogResult.from_dict(bad)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_dict({"poll_interval_seconds": 5, "delayed_fill_threshold_seconds": 60})


class TestModuleHygiene(unittest.TestCase):
    def test_no_network_subprocess_or_broker_imports(self):
        # Regression: red if I/O-capable modules are imported into the watchdog core.
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0] if node.level == 0 else "." + (node.module or ""))
        allowed = {"__future__", "math", "dataclasses", "datetime", "typing", ".p5_safety_priority"}
        self.assertTrue(imported <= allowed, imported - allowed)
        src = MODULE_PATH.read_text(encoding="utf-8")
        for word in ("socket", "subprocess", "urllib", "requests", "http.client", "asyncio",
                     "os.system", "__import__", "importlib"):
            self.assertNotIn(word, src.split('"""', 2)[2], word)


if __name__ == "__main__":
    unittest.main()
