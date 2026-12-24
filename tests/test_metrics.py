# -*- coding: utf-8 -*-
"""Тесты сбора метрик нагрузки (app/metrics.py)."""

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import metrics  # noqa: E402


class CpuPercentBetweenTests(unittest.TestCase):
    def test_first_snapshot_none(self):
        self.assertIsNone(metrics.cpu_percent_between(None, (100, 200)))

    def test_half_busy(self):
        prev = (100, 200)   # idle 100, total 200
        cur = (150, 300)    # +50 idle, +100 total -> busy 50%
        self.assertAlmostEqual(metrics.cpu_percent_between(prev, cur), 50.0)

    def test_fully_busy(self):
        prev = (100, 200)
        cur = (100, 300)    # idle не вырос — 100% busy
        self.assertAlmostEqual(metrics.cpu_percent_between(prev, cur), 100.0)

    def test_fully_idle(self):
        prev = (100, 200)
        cur = (200, 300)
        self.assertAlmostEqual(metrics.cpu_percent_between(prev, cur), 0.0)

    def test_zero_delta_none(self):
        self.assertIsNone(metrics.cpu_percent_between((100, 200), (100, 200)))

    def test_clamped(self):
        # idle вырос больше total — паразитный случай, не >100 и не <0
        value = metrics.cpu_percent_between((100, 200), (400, 300))
        self.assertTrue(0.0 <= value <= 100.0)


class LogPathForTests(unittest.TestCase):
    def test_hourly_rotation_name(self):
        ts = time.mktime(time.strptime("2026-12-24 18:31:05", "%Y-%m-%d %H:%M:%S"))
        path = metrics.log_path_for("/data/logs", now=ts)
        self.assertEqual(path, os.path.join("/data/logs", "metrics-20261224-18.log"))

    def test_hour_boundary_changes_file(self):
        ts1 = time.mktime(time.strptime("2026-12-24 18:59:59", "%Y-%m-%d %H:%M:%S"))
        ts2 = time.mktime(time.strptime("2026-12-24 19:00:00", "%Y-%m-%d %H:%M:%S"))
        self.assertNotEqual(metrics.log_path_for("/x", now=ts1),
                            metrics.log_path_for("/x", now=ts2))


class CleanupOldLogsTests(unittest.TestCase):
    def _make_file(self, directory, name, age_hours):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("line\n")
        old = time.time() - age_hours * 3600.0
        os.utime(path, (old, old))
        return path

    def test_removes_older_than_keep(self):
        with tempfile.TemporaryDirectory() as tmp:
            fresh = self._make_file(tmp, "metrics-20261224-12.log", age_hours=1)
            stale = self._make_file(tmp, "metrics-20261224-06.log", age_hours=7)
            removed = metrics.cleanup_old_logs(tmp, keep_hours=6)
            self.assertEqual(removed, ["metrics-20261224-06.log"])
            self.assertTrue(os.path.exists(fresh))
            self.assertFalse(os.path.exists(stale))

    def test_keeps_files_inside_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_file(tmp, "metrics-20261224-09.log", age_hours=5.9)
            removed = metrics.cleanup_old_logs(tmp, keep_hours=6)
            self.assertEqual(removed, [])

    def test_ignores_foreign_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = self._make_file(tmp, "streams.json", age_hours=100)
            removed = metrics.cleanup_old_logs(tmp, keep_hours=6)
            self.assertEqual(removed, [])
            self.assertTrue(os.path.exists(other))


class ContainerCpuPercentTests(unittest.TestCase):
    def test_normal(self):
        st = {
            "cpu_stats": {
                "cpu_usage": {"total_usage": 300, "percpu_usage": [1, 1]},
                "system_cpu_usage": 1000,
                "online_cpus": 2,
            },
            "precpu_stats": {
                "cpu_usage": {"total_usage": 200},
                "system_cpu_usage": 500,
            },
        }
        # delta cpu=100, delta sys=500, 2 ядра -> 40%
        self.assertAlmostEqual(metrics._container_cpu_percent(st), 40.0)

    def test_malformed_none(self):
        self.assertIsNone(metrics._container_cpu_percent({}))
        self.assertIsNone(metrics._container_cpu_percent({"cpu_stats": {}}))


class CollectLineTests(unittest.TestCase):
    def test_first_tick_host_only(self):
        line, _ = metrics._collect_line(None, client=None)
        # В контейнере/Linux /proc/stat есть — «host cpu=»; на Windows-хосте
        # разработки /proc нет — честное «host n/a».
        if os.path.exists("/proc/stat"):
            self.assertIn("host cpu=", line)
        else:
            self.assertIn("host n/a", line)

    def test_includes_timestamp_and_no_workers_without_client(self):
        line, prev = metrics._collect_line(None, client=None)
        self.assertRegex(line, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
        self.assertNotIn("cpu=%", line.split("host")[1])


class ReadRecentTests(unittest.TestCase):
    def _write(self, directory, name, lines):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def test_parses_host_and_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "metrics-20261224-20.log", [
                "2026-12-24 20:01:33 | host cpu=12.3% load1=0.41 mem=41.2% | "
                "radio-main cpu=34.0% mem=612MB | radio-backup cpu=n/a% mem=n/aMB",
            ])
            now = time.mktime(time.strptime("2026-12-24 20:05:00",
                                            "%Y-%m-%d %H:%M:%S"))
            points = metrics.read_recent(tmp, minutes=60, now=now)
            self.assertEqual(len(points), 1)
            p = points[0]
            self.assertAlmostEqual(p["host_cpu"], 12.3)
            self.assertAlmostEqual(p["load1"], 0.41)
            self.assertAlmostEqual(p["host_mem"], 41.2)
            self.assertEqual(p["workers"]["radio-main"],
                             {"cpu": 34.0, "mem_mb": 612})
            self.assertEqual(p["workers"]["radio-backup"],
                             {"cpu": None, "mem_mb": None})

    def test_filters_by_window_and_sorts(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "metrics-20261224-18.log", [
                "2026-12-24 18:00:00 | host cpu=5.0% load1=0.10 mem=30.0%",
            ])
            self._write(tmp, "metrics-20261224-19.log", [
                "2026-12-24 19:30:00 | host cpu=6.0% load1=0.20 mem=31.0%",
            ])
            now = time.mktime(time.strptime("2026-12-24 20:05:00",
                                            "%Y-%m-%d %H:%M:%S"))
            points = metrics.read_recent(tmp, minutes=60, now=now)
            self.assertEqual(len(points), 1)
            self.assertAlmostEqual(points[0]["host_cpu"], 6.0)

    def test_host_na_and_garbage_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "metrics-20261224-20.log", [
                "2026-12-24 20:01:33 | host n/a",
                "полностью битая строка",
                "2026-12-24 20:02:33 | host cpu=7.0% load1=0.50 mem=35.0%",
            ])
            now = time.mktime(time.strptime("2026-12-24 20:05:00",
                                            "%Y-%m-%d %H:%M:%S"))
            points = metrics.read_recent(tmp, minutes=60, now=now)
            self.assertEqual(len(points), 2)
            self.assertIsNone(points[0]["host_cpu"])
            self.assertEqual(points[0]["workers"], {})
            self.assertAlmostEqual(points[1]["host_cpu"], 7.0)

    def test_missing_dir_returns_empty(self):
        self.assertEqual(
            metrics.read_recent("/nonexistent-metrics-dir-xyz", minutes=60), [])

    def test_host_mem_total_gb(self):
        if os.path.exists("/proc/meminfo"):
            self.assertGreater(metrics.host_mem_total_gb(), 0.1)


class StartMetricsLoggerTests(unittest.TestCase):
    def test_returns_none_on_second_start(self):
        first = metrics.start_metrics_logger(
            log_dir=tempfile.mkdtemp(), interval=9999, keep_hours=1)
        self.assertIsNotNone(first)
        second = metrics.start_metrics_logger()
        self.assertIsNone(second)
        first.set()


if __name__ == "__main__":
    unittest.main()
