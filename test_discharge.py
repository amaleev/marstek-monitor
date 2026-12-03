import unittest

from discharge import CoverageTimeline, discharge_report


def sample(timestamp, soc, *, backup=0, grid=0, pv=0, rated=5120, interval=None, trace=None,
           backup_energy=None, grid_energy=None, grid_input_energy=None):
    return timestamp, {
        "offgrid_power": backup, "ongrid_power": grid, "pv_power": pv,
        "bat_soc": soc, "bat_cap": rated,
        "total_load_energy": backup_energy, "total_grid_output_energy": grid_energy,
        "total_grid_input_energy": grid_input_energy,
    }, interval, trace


class DischargeReportTest(unittest.TestCase):
    def test_stalled_counter_during_variable_load_blocks_capacity_comparison(self):
        readings = [
            sample(i * 10, 100 - i // 18, backup=(1023, 1025)[i % 2],
                   backup_energy=7000 if i == 0 else 7001)
            for i in range(361)
        ]
        report = discharge_report(readings, 0, 3600, interval=10)

        self.assertEqual(report["backup_wh"], 1024)
        self.assertEqual(report["energy_source"], "power")
        self.assertFalse(report["valid_for_comparison"])
        self.assertTrue(report["issues"])
        conflict, = report["counter_conflicts"]
        self.assertEqual(conflict["output"], "backup")
        self.assertEqual(conflict["counter_wh"], 1)
        self.assertEqual(conflict["power_wh"], 1024)

    def test_earlier_counter_growth_does_not_mask_a_later_freeze(self):
        readings = [
            sample(i * 10, 100 - i // 18, backup=(400, 1600)[i % 2],
                   backup_energy=7000 + min(i * 10, 2400) * 1000 // 3600)
            for i in range(361)
        ]
        report = discharge_report(readings, 0, 3600, interval=10)
        self.assertEqual(report["backup_wh"], 1000)
        self.assertFalse(report["valid_for_comparison"])
        conflict, = report["counter_conflicts"]
        self.assertEqual((conflict["counter_wh"], conflict["power_wh"]), (666, 1000))

    def test_batched_counter_catching_up_at_end_of_span_remains_usable(self):
        readings = [
            sample(i * 10, 100 - i // 18, backup=(400, 1600)[i % 2],
                   backup_energy=7000 + (i * 10 // 600) * 600 * 1000 // 3600)
            for i in range(361)
        ]
        report = discharge_report(readings, 0, 3600, interval=10)
        self.assertEqual(report["backup_wh"], 1000)
        self.assertEqual(report["energy_source"], "counter")
        self.assertTrue(report["valid_for_comparison"])
        self.assertFalse(report["counter_conflicts"])

    def test_whole_wh_rounding_does_not_accumulate_across_missed_polls(self):
        readings = []
        for i in range(2201):
            seconds = i * 10
            if i % 11 == 10:
                readings.append((seconds, None, 10, None))
            else:
                # A working whole-Wh meter advances once every 200 s at 18 W.
                readings.append(sample(seconds, 99, backup=18, backup_energy=7000 + seconds // 200))
        report = discharge_report(readings, 0, 22000, interval=10)

        self.assertEqual(report["covered_seconds"], 18000)
        self.assertAlmostEqual(report["backup_wh"], 90)
        estimate = report["short_gap_estimate"]
        self.assertEqual(estimate["seconds"], 4000)
        self.assertAlmostEqual(estimate["backup_wh"], 20)
        self.assertAlmostEqual(estimate["delivered_wh"], 110)
        self.assertFalse(report["counter_conflicts"])

    def test_periodic_gaps_do_not_phase_lock_covered_energy_to_the_counter_ticks(self):
        # At 72 W the meter ticks twice in each 100 s cycle. A missed poll
        # leaves 80 s (1.6 Wh) covered, whichever side of a tick we start on.
        for phase in (0, 2):
            with self.subTest(phase_seconds=phase * 10):
                readings = []
                for i in range(1001):
                    if i % 10 == 9:
                        readings.append((10 * i, None, 10, None))
                    else:
                        meter_wh = 7000 + (i + phase) // 5
                        readings.append(sample(10 * i, 99, backup=72, backup_energy=meter_wh))
                report = discharge_report(readings, 0, 10000, interval=10)
                self.assertEqual(report["covered_seconds"], 8000)
                self.assertAlmostEqual(report["backup_wh"], 160)
                self.assertAlmostEqual(report["short_gap_estimate"]["delivered_wh"], 200)
                self.assertFalse(report["counter_conflicts"])

    def test_always_zero_counter_keeps_power_fallback_available_for_comparison(self):
        readings = [sample(i * 10, 100 - i // 18, backup=1024, backup_energy=0) for i in range(361)]
        report = discharge_report(readings, 0, 3600, interval=10)
        self.assertEqual(report["backup_wh"], 1024)
        self.assertEqual(report["energy_source"], "power")
        self.assertTrue(report["valid_for_comparison"])
        self.assertFalse(report.get("counter_conflicts"))

    def test_device_counter_captures_rapid_load_changes_and_pulses_between_polls(self):
        readings = [
            sample(0, 95, backup=0, backup_energy=1000),
            sample(10, 85, backup=1800, backup_energy=1000),
            sample(20, 80, backup=0, backup_energy=1004),
            sample(30, 74, backup=0, backup_energy=1011),
        ]
        report = discharge_report(readings, 0, 30, interval=10)
        self.assertEqual(report["backup_wh"], 11)
        self.assertEqual(report["grid_wh"], 0)
        self.assertEqual(report["energy_source"], "counter")
        self.assertTrue(report["valid_for_comparison"])

    def test_grid_and_backup_choose_sources_independently(self):
        readings = [
            sample(0, 95, backup=0, grid=360, backup_energy=400, grid_energy=0),
            sample(10, 85, backup=720, grid=720, backup_energy=402, grid_energy=0),
            sample(20, 74, backup=0, grid=1080, backup_energy=405, grid_energy=0),
        ]
        report = discharge_report(readings, 0, 20, interval=10)
        self.assertEqual((report["backup_wh"], report["grid_wh"], report["delivered_wh"]), (5, 4, 9))
        self.assertEqual(report["energy_source"], "mixed")

    def test_falls_back_to_time_weighted_power_when_counter_is_unusable(self):
        for counters in ((0, 0, 0), (900, 900, 900), (10, None, 15), (10, 14, 0), (0, -1, 1)):
            with self.subTest(counters=counters):
                readings = [
                    sample(0, 95, backup=360, backup_energy=counters[0]),
                    sample(10, 85, backup=1080, backup_energy=counters[1]),
                    sample(25, 74, backup=360, backup_energy=counters[2]),
                ]
                report = discharge_report(readings, 0, 25, interval=10)
                self.assertEqual(report["backup_wh"], 5)
                self.assertEqual(report["energy_source"], "power")

    def test_counter_cannot_include_grid_import_or_uncovered_time(self):
        readings = [
            sample(0, 97, backup=360, backup_energy=100),
            sample(10, 94, backup=360, backup_energy=101),
            sample(20, 94, backup=360, grid=-200, backup_energy=104),
            sample(30, 92, backup=360, backup_energy=111),
            sample(40, 89, backup=360, backup_energy=113),
            sample(100, 75, backup=360, backup_energy=130),
            sample(110, 74, backup=360, backup_energy=132),
        ]
        report = discharge_report(readings, 0, 110, interval=10)
        self.assertEqual(report["backup_wh"], 5)
        self.assertEqual(report["energy_source"], "counter")
        self.assertEqual(report["gap_seconds"], 60)
        self.assertEqual(report["charging_seconds"], 20)

    def test_counter_jump_above_battery_capacity_and_stalled_counter_use_power(self):
        for counters in ((1, 8000, 8000, 8000), (1, 2, 2, 2)):
            with self.subTest(counters=counters):
                readings = [sample(10 * i, 95 - 7 * i, backup=360, backup_energy=value)
                            for i, value in enumerate(counters)]
                report = discharge_report(readings, 0, 30, interval=10)
                self.assertEqual(report["delivered_wh"], 3)
                self.assertEqual(report["energy_source"], "power")

    def test_station_input_counter_prevents_counting_possible_passthrough(self):
        first = sample(0, 95, backup=360, grid_input_energy=100, trace=("run", 1, 0))
        second = sample(10, 94, backup=360, grid_input_energy=100, trace=("run", 2, 0))
        for elapsed, cycle in ((20, 3), (31, 4)):
            with self.subTest(elapsed=elapsed):
                last = sample(elapsed, 74, backup=720, grid_input_energy=105, trace=("run", cycle, 0))
                report = discharge_report([first, second, last], 0, elapsed, interval=10)
                self.assertEqual(report["delivered_wh"], 1)
                self.assertIsNone(report["short_gap_estimate"])
                self.assertTrue(report["charging_detected"])

    def test_short_gap_estimate_uses_actual_timestamps_and_remains_separate(self):
        readings = [
            sample(0, 95, backup=360, trace=("run", 1, 0)),
            sample(10, 94, backup=360, trace=("run", 2, 0)),
            (20, None, 10, ("run", 3, 3)),
            sample(31, 76, backup=1080, trace=("run", 4, 3)),
            sample(41, 74, backup=1080, trace=("run", 5, 3)),
        ]
        report = discharge_report(readings, 0, 41, interval=10)
        self.assertEqual(report["delivered_wh"], 4)
        self.assertEqual(report["covered_seconds"], 20)
        self.assertEqual(report["gap_seconds"], 21)
        self.assertFalse(report["valid_for_comparison"])
        estimate = report["short_gap_estimate"]
        self.assertEqual((estimate["seconds"], estimate["grid_wh"]), (21, 0))
        self.assertAlmostEqual(estimate["backup_wh"], 4.2)
        self.assertAlmostEqual(estimate["delivered_wh"], 8.2)

    def test_short_gap_estimate_excludes_restarts_multiple_misses_and_input(self):
        incomplete_charging = sample(20, 90, backup=None, grid=-100, trace=("run", 3, 0))
        scenarios = [
            ([], sample(31, 84, backup=360, trace=("new-run", 1, 0))),
            ([], sample(31, 84, backup=360, trace=("run", 5, 0))),
            ([], sample(41, 84, backup=360, trace=("run", 4, 0))),
            ([(20, None, 10, None), (21, None, 10, None)], sample(31, 84, backup=360)),
            ([incomplete_charging], sample(31, 84, backup=360, trace=("run", 4, 0))),
            ([], sample(31, 84, backup=360, pv=50, trace=("run", 4, 0))),
        ]
        for between, last in scenarios:
            with self.subTest(between=between, last=last):
                readings = [
                    sample(0, 95, backup=360, trace=("run", 1, 0)),
                    sample(10, 94, backup=360, trace=("run", 2, 0)),
                    *between, last,
                ]
                report = discharge_report(readings, 0, last[0], interval=10)
                self.assertEqual(report["delivered_wh"], 1)
                self.assertIsNone(report["short_gap_estimate"])

    def test_integrates_both_outputs_and_reports_soc_window(self):
        readings = [
            sample(0, 95, backup=700, grid=300),
            sample(1800, 85, backup=900, grid=100),
            sample(3600, 75, backup=800, grid=200),
        ]
        report = discharge_report(readings, 0, 3600, interval=1800)
        self.assertEqual(report["backup_wh"], 825)
        self.assertEqual(report["grid_wh"], 175)
        self.assertEqual(report["delivered_wh"], 1000)
        self.assertEqual(report["covered_seconds"], 3600)
        self.assertEqual((report["soc_start"], report["soc_end"], report["rated_wh"]), (95, 75, 5120))
        self.assertTrue(report["valid_for_comparison"])

    def test_excludes_intervals_with_charging_instead_of_counting_backup_passthrough(self):
        readings = [
            sample(0, 90, backup=300),
            sample(300, 90, backup=300, grid=-100),
            sample(600, 91, backup=300, pv=100),
            sample(900, 90, backup=300),
            sample(1200, 89, backup=300),
        ]
        report = discharge_report(readings, 0, 1200, interval=300)
        self.assertEqual(report["delivered_wh"], 25)
        self.assertEqual(report["excluded_seconds"], 900)
        self.assertFalse(report["valid_for_comparison"])

    def test_does_not_bridge_large_gaps_or_fill_window_edges(self):
        readings = [
            sample(300, 95, backup=480),
            sample(600, 93, backup=480),
            (900, None, None, None),
            sample(1800, 80, backup=None),
            sample(2100, 75, backup=480),
            sample(2400, 72, backup=480),
        ]
        report = discharge_report(readings, 0, 2700, interval=300)
        self.assertEqual(report["delivered_wh"], 80)
        self.assertEqual(report["covered_seconds"], 600)
        self.assertEqual(report["max_gap_seconds"], 1500)
        self.assertEqual((report["observed_start"], report["observed_end"]), (300, 2400))
        self.assertFalse(report["valid_for_comparison"])

    def test_missing_or_single_sample_reports_no_measurement(self):
        for readings in ([], [sample(300, 95, backup=200)]):
            with self.subTest(readings=readings):
                report = discharge_report(readings, 0, 600, interval=300)
                self.assertIsNone(report["delivered_wh"])
                self.assertEqual(report["covered_seconds"], 0)
                self.assertFalse(report["valid_for_comparison"])

    def test_failed_poll_is_not_counted_as_zero_power_or_interpolated(self):
        readings = [sample(0, 95, backup=500), (1, None, 1, None), sample(2, 74, backup=500)]
        report = discharge_report(readings, 0, 2, interval=1)
        self.assertIsNone(report["delivered_wh"])
        self.assertEqual(report["excluded_seconds"], 2)
        self.assertFalse(report["valid_for_comparison"])

    def test_failed_polls_at_either_boundary_are_counted_as_gaps(self):
        for failure in (10, 310):
            with self.subTest(failure=failure):
                readings = [sample(t, 100 - t // 10, backup=360) if t != failure else (t, None, 10, None)
                            for t in range(10, 311, 10)]
                report = discharge_report(readings, 0, 320, interval=10)
                self.assertEqual(report["delivered_wh"], 29)
                self.assertEqual(report["gap_seconds"], 10)
                self.assertEqual(report["failed_samples"], 1)
                self.assertEqual(report["coverage"]["seconds"]["edges"], 20)
                self.assertFalse(report["valid_for_comparison"])

    def test_historical_cadence_is_preserved_when_current_interval_changes(self):
        readings = [sample(0, 95, backup=500, interval=300),
                    sample(300, 74, backup=500, interval=1),
                    sample(302, 74, backup=500, interval=1)]
        report = discharge_report(readings, 0, 302, interval=1)
        self.assertEqual(report["covered_seconds"], 302)

    def test_successful_retry_accounts_for_delay_between_consecutive_cycles(self):
        readings = [sample(0, 95, backup=360, trace=("run1", 1, 1.0)),
                    sample(17.15, 74, backup=360, trace=("run1", 2, 1.20, True))]
        report = discharge_report(readings, 0, 17.15, interval=10)
        self.assertEqual(report["retry_bridged_intervals"], 1)
        self.assertEqual(report["gap_seconds"], 0)
        self.assertEqual(report["covered_seconds"], 17.15)
        self.assertAlmostEqual(report["delivered_wh"], 1.715)
        self.assertTrue(report["valid_for_comparison"])
        self.assertEqual(report["coverage"]["seconds"], {"retry": 17.15})

    def test_auxiliary_retry_time_does_not_mark_or_bridge_power_readings(self):
        first = sample(0, 95, backup=360, trace=("run1", 1, 0.0, False))
        for elapsed, reason in ((10, "covered"), (18, "gap")):
            with self.subTest(elapsed=elapsed):
                second = sample(elapsed, 74, backup=360, trace=("run1", 2, 2.0, False))
                report = discharge_report([first, second], 0, elapsed, interval=10)
                self.assertEqual(report["coverage"]["seconds"], {reason: elapsed})
                self.assertEqual(report["retry_bridged_intervals"], 0)

    def test_long_gap_without_enough_retry_time_is_still_excluded(self):
        for trace in (None, ("run1", 2, 1.0), ("run1", 2, 2.0)):
            old_trace = ("run1", 1, 1.0) if trace else None
            with self.subTest(trace=trace):
                readings = [sample(0, 95, backup=360, trace=old_trace),
                            sample(20, 74, backup=360, trace=trace)]
                report = discharge_report(readings, 0, 20, interval=10)
                self.assertEqual(report["retry_bridged_intervals"], 0)
                self.assertEqual(report["gap_seconds"], 20)
                self.assertIsNone(report["delivered_wh"])

    def test_retry_time_does_not_bridge_a_restart_or_skipped_cycle(self):
        for trace in (("run2", 2, 10.0), ("run1", 3, 10.0), None):
            with self.subTest(trace=trace):
                readings = [sample(0, 95, backup=360, trace=("run1", 1, 1.0)),
                            sample(10, 74, backup=360, trace=trace)]
                report = discharge_report(readings, 0, 10, interval=10)
                self.assertEqual(report["retry_bridged_intervals"], 0)
                self.assertEqual(report["gap_seconds"], 10)
                self.assertIsNone(report["delivered_wh"])

    def test_retry_time_does_not_override_explicit_missing_reading(self):
        readings = [sample(0, 95, backup=360, trace=("run1", 1, 1.0)),
                    (10, None, 10, ("run1", 2, 4.0)),
                    sample(20, 74, backup=360, trace=("run1", 3, 6.0))]
        report = discharge_report(readings, 0, 20, interval=10)
        self.assertEqual(report["retry_bridged_intervals"], 0)
        self.assertEqual(report["gap_seconds"], 20)
        self.assertIsNone(report["delivered_wh"])

    def test_retry_eligible_pair_during_charging_is_still_excluded(self):
        readings = [sample(0, 95, backup=360, trace=("run1", 1, 1.0)),
                    sample(18, 74, backup=360, grid=-20, trace=("run1", 2, 2.5))]
        report = discharge_report(readings, 0, 18, interval=10)
        self.assertEqual(report["retry_bridged_intervals"], 0)
        self.assertEqual(report["gap_seconds"], 0)
        self.assertEqual(report["excluded_seconds"], 18)
        self.assertIsNone(report["delivered_wh"])

    def test_does_not_compare_when_soc_rises_or_span_is_small(self):
        for soc in ((95, 97, 63), (95, 94, 92)):
            with self.subTest(soc=soc):
                readings = [sample(index * 300, value, backup=1000) for index, value in enumerate(soc)]
                report = discharge_report(readings, 0, 600, interval=300)
                self.assertGreater(report["delivered_wh"], 0)
                self.assertFalse(report["valid_for_comparison"])

    def test_coverage_breakdown_shows_each_excluded_reason_and_merges_segments(self):
        readings = [
            sample(10, 95, backup=360),
            sample(20, 94, backup=360),
            sample(30, 93, backup=360, grid=-50),
            sample(40, 92, backup=360, pv=100),
            sample(50, 91, backup=360),
            (60, None, 10, None),
            sample(70, 89, backup=360),
            sample(80, 88, backup=360),
            sample(90, 87, backup=360),
        ]
        report = discharge_report(readings, 0, 100, interval=10)
        self.assertEqual(report["coverage"]["seconds"], {
            "edges": 20, "covered": 30, "grid": 10, "grid_pv": 10, "pv": 10, "gap": 20,
        })
        self.assertEqual(report["coverage"]["timeline"], {
            "resolution": "exact",
            "segments": [
                [0, 10, "edges"], [10, 20, "covered"], [20, 30, "grid"],
                [30, 40, "grid_pv"], [40, 50, "pv"], [50, 70, "gap"],
                [70, 90, "covered"], [90, 100, "edges"],
            ],
        })
        self.assertEqual(report["charging_seconds"], 30)
        self.assertTrue(report["charging_detected"])
        self.assertEqual(report["excluded_seconds"], 70)

    def test_no_usable_readings_preserve_charging_evidence(self):
        report = discharge_report([sample(10, 90, backup=None, grid=-50)], 0, 20, interval=10)
        self.assertTrue(report["charging_detected"])
        self.assertEqual(report["charging_seconds"], 0)
        self.assertEqual(report["coverage"]["seconds"], {"no_data": 20})

    def test_dense_timeline_preserves_durations_with_bounded_output(self):
        timeline = CoverageTimeline(0, 1000)
        for tick in range(1000):
            timeline.add(tick, tick + 1, "gap" if tick % 2 else "covered")
        result = timeline.result()
        self.assertEqual(result["timeline"]["resolution"], "bucket")
        buckets = result["timeline"]["buckets"]
        self.assertLessEqual(len(buckets), 240)
        self.assertAlmostEqual(sum(bucket[2].get("gap", 0) for bucket in buckets), 500)
        self.assertAlmostEqual(sum(bucket[2].get("covered", 0) for bucket in buckets), 500)
        self.assertEqual(result["seconds"], {"covered": 500, "gap": 500})
