import tempfile
import unittest
from unittest import mock
from pathlib import Path

import resource_limits


class CgroupLimitsTests(unittest.TestCase):
    def test_selects_current_cgroup_and_unescapes_mount(self):
        groups = "0::/tenant/job\n"
        mounts = "31 20 0:27 /tenant /sys/fs/cgroup/a\\040b rw - cgroup2 cgroup rw\n"
        mount, current = resource_limits._cgroup2_location(groups, mounts)
        self.assertEqual(mount.name, "a b")
        self.assertEqual(current, mount / "job")

    def test_parent_quota_wins_and_fraction_is_rounded_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / "child"
            child.mkdir()
            (root / "cpu.max").write_text("250000 100000\n", encoding="ascii")
            (child / "cpu.max").write_text("800000 100000\n", encoding="ascii")
            self.assertEqual(resource_limits._quota_from_tree(root, child), (2, True))
            (root / "cpu.max").write_text("50000 100000\n", encoding="ascii")
            self.assertEqual(resource_limits._quota_from_tree(root, child), (1, True))
            (root / "cpu.max").write_text("max 100000\n", encoding="ascii")
            self.assertEqual(resource_limits._quota_from_tree(root, child), (8, True))
            (child / "cpu.max").write_text("bad\n", encoding="ascii")
            self.assertEqual(resource_limits._quota_from_tree(root, child), (None, False))

    def test_budget_is_minimum_or_conservative_when_unknown(self):
        fake_path = mock.Mock()
        fake_path.read_text.side_effect = ["0::/\n", "31 20 0:27 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n"]
        with mock.patch.object(resource_limits.sys, "platform", "linux"), \
             mock.patch.object(resource_limits.os, "sched_getaffinity", return_value=set(range(8)), create=True), \
             mock.patch.object(resource_limits, "Path", return_value=fake_path), \
             mock.patch.object(resource_limits, "_cgroup2_location", return_value=("root", "leaf")), \
             mock.patch.object(resource_limits, "_quota_from_tree", return_value=(3, True)):
            self.assertEqual(resource_limits.cpu_budget()["effective"], 3)
        fake_path.read_text.side_effect = OSError("unavailable")
        with mock.patch.object(resource_limits.sys, "platform", "linux"), \
             mock.patch.object(resource_limits.os, "sched_getaffinity", return_value=set(range(8)), create=True), \
             mock.patch.object(resource_limits, "Path", return_value=fake_path):
            budget = resource_limits.cpu_budget()
        self.assertEqual(budget["effective"], 1)
        self.assertFalse(budget["quota_checked"])

    def test_memory_hierarchy_uses_tightest_available_headroom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / 'child'
            child.mkdir()
            (root / 'memory.max').write_text('1000')
            (root / 'memory.current').write_text('700')
            (child / 'memory.max').write_text('500')
            (child / 'memory.current').write_text('100')
            self.assertEqual(resource_limits._memory_from_tree(root, child), (500, 300, True))
            (child / 'memory.max').write_text('max')
            self.assertEqual(resource_limits._memory_from_tree(root, child), (1000, 300, True))
            (root / 'memory.current').write_text('bad')
            self.assertEqual(resource_limits._memory_from_tree(root, child), (None, None, False))

    def test_memory_budget_reports_cgroup_headroom_and_unknown_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'meminfo').write_text('MemTotal: 10 kB\nMemAvailable: 8 kB\n')
            (root / 'cgroup').write_text('0::/\n')
            (root / 'mountinfo').write_text('synthetic')
            (root / 'memory.max').write_text('5000')
            (root / 'memory.current').write_text('2000')
            paths = {'/proc/meminfo': root / 'meminfo', '/proc/self/cgroup': root / 'cgroup',
                     '/proc/self/mountinfo': root / 'mountinfo'}
            with mock.patch.object(resource_limits, 'Path', side_effect=lambda name: paths[name]), \
                 mock.patch.object(resource_limits, '_cgroup2_location', return_value=(root, root)):
                budget = resource_limits.memory_budget()
                self.assertEqual(budget['host_total_bytes'], 10240)
                self.assertEqual(budget['effective_available_bytes'], 3000)
                self.assertTrue(budget['quota_checked'])
                (root / 'memory.max').write_text('invalid')
                budget = resource_limits.memory_budget()
                self.assertIsNone(budget['effective_available_bytes'])
                self.assertFalse(budget['quota_checked'])

    def test_percentage_and_slot_budget(self):
        with mock.patch.object(resource_limits, 'cpu_budget', return_value={'effective': 8}):
            self.assertEqual(resource_limits.threads_per_job(1), 6)
            self.assertEqual(resource_limits.threads_per_job(1, 100), 8)
            self.assertEqual(resource_limits.threads_per_job(2, 100), 4)
            self.assertEqual(resource_limits.threads_per_job(20, 85), 1)
            for invalid in (0, 101, True):
                with self.assertRaises(ValueError):
                    resource_limits.threads_per_job(1, invalid)

    def test_refuses_missing_or_unsafe_cgroup(self):
        mount = "31 20 0:27 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n"
        self.assertIsNone(resource_limits._cgroup2_location("0::/../escape\n", mount))
        self.assertIsNone(resource_limits._cgroup2_location("3:cpu:/group\n", mount))


if __name__ == "__main__":
    unittest.main()
