"""How many processes a build uses. The build in processes of their own is checked against the
real game by the manager's own run (no game is needed here)."""
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import bundle_builder


class Workers(unittest.TestCase):
    def test_a_patch_stays_in_the_worker_and_a_library_build_uses_half_the_processors(self):
        with patch.object(bundle_builder.os, 'cpu_count', lambda: 16):
            self.assertEqual(bundle_builder.build_workers({}, 3), 1)
            self.assertEqual(bundle_builder.build_workers({}, 1604), 8)
            self.assertEqual(bundle_builder.build_workers({}, 10), 8)
            self.assertEqual(bundle_builder.build_workers({'buildWorkers': 1}, 1604), 1)
            self.assertEqual(bundle_builder.build_workers({'buildWorkers': 99}, 1604), 16)
        with patch.object(bundle_builder.os, 'cpu_count', lambda: 2):
            self.assertEqual(bundle_builder.build_workers({}, 1604), 1)

    def test_results_keep_the_order_of_the_tasks_and_each_is_heard_of_at_once(self):
        heard = []
        results = bundle_builder.Pool({'buildWorkers': 1}).run(lambda value: value * 2, [3, 1, 2], lambda done, index, result: heard.append((done, index, result)))
        self.assertEqual(results, [6, 2, 4])
        self.assertEqual(heard, [(1, 0, 6), (2, 1, 2), (3, 2, 4)])

    def test_a_finished_bundle_is_reported_while_an_earlier_one_is_still_building(self):
        reported = Event()
        heard = []

        def build(name):
            if name == 'slow':
                self.assertTrue(reported.wait(3), 'No progress before the batch finished')
            return name

        def progress(done, index, result):
            heard.append((done, index, result))
            reported.set()

        pool = bundle_builder.Pool({'buildWorkers': 2})
        with ThreadPoolExecutor(max_workers=2) as pool.executor:
            results = pool.run(build, ['slow', 'fast'], progress)
        self.assertEqual(heard, [(1, 1, 'fast'), (2, 0, 'slow')])
        self.assertEqual(results, ['slow', 'fast'])


if __name__ == '__main__':
    unittest.main()
