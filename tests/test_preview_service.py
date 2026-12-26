"""A worker may outlive the installed game version."""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import pc_layout
import worker


class PreviewWorkerTest(unittest.TestCase):
    def test_catalogue_and_preview_use_one_game_revision(self):
        calls = [
            {'action': 'preview-warm', 'gameVersion': '1'},
            {'action': 'operator-parts', 'gameVersion': '1'},
            {'action': 'operator-parts', 'gameVersion': '2'},
            {'action': 'build-bundles', 'gameVersion': '2'},
        ]
        messages = [json.dumps({'id': i, 'request': dict(call, gamePath='')}) for i, call in enumerate(calls)]
        stdin = io.TextIOWrapper(io.BytesIO(('\n'.join(messages) + '\n').encode()))
        stdout = io.TextIOWrapper(io.BytesIO())
        with patch.object(sys, 'stdin', stdin), patch.object(sys, 'stdout', stdout), \
             patch.object(worker, 'reset_game_caches', wraps=worker.reset_game_caches) as reset, \
             patch.object(pc_layout, 'operator_parts', side_effect=[{'a': ['p']}, {'a': ['q']}]) as lookup:
            worker.serve()
        results = [json.loads(line)['result'] for line in stdout.buffer.getvalue().splitlines()]
        self.assertEqual([results[i]['operators'] for i in (1, 2)], [{'a': ['p']}, {'a': ['q']}])
        self.assertEqual(lookup.call_count, 2)
        reset.assert_called_once()
        self.assertFalse(results[3]['success'])
