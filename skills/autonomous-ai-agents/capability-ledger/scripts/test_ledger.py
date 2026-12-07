import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ledger', Path(__file__).with_name('ledger.py'))
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)


class LedgerTests(unittest.TestCase):
    def test_changes_and_failure_are_not_removals(self):
        self.assertEqual(ledger.changes(['a', 'b'], ['b', 'c'])['removed'], ['a'])
        self.assertEqual(ledger.changes(None, [])['status'], 'unknown')
        result = ledger.changes({'a':'enabled'}, {'a':'disabled', 'b':'enabled'})
        self.assertEqual(result['added'], ['b'])
        self.assertEqual(result['status_changed'][0]['from'], 'enabled')

    def test_snapshot_history_and_profile_isolation(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            root = Path(a)
            skill = root / 'skills' / 'category' / 'demo'
            skill.mkdir(parents=True)
            (skill / 'SKILL.md').write_text('not stored')
            with patch.object(ledger, 'inventory_plugins', return_value={'demo':'enabled'}), patch.dict(os.environ, {'HERMES_HOME': a}), patch('sys.argv', ['ledger', 'snapshot']):
                with patch('builtins.print'):
                    self.assertEqual(ledger.main(), 0)
                (skill / 'SKILL.md').unlink()
                with patch('builtins.print'):
                    self.assertEqual(ledger.main(), 0)
            records = ledger.load(ledger.storage(root), 'history.json', [])
            self.assertEqual(records[-1]['changes']['skills_on_disk']['removed'], ['category/demo'])
            self.assertNotIn('not stored', json.dumps(records))
            self.assertEqual(ledger.load(ledger.storage(Path(b)), 'history.json', []), [])

    def test_plugin_failure_unknown_not_empty(self):
        with tempfile.TemporaryDirectory() as a, patch.object(ledger, 'inventory_plugins', side_effect=ValueError('secret')):
            with patch.dict(os.environ, {'HERMES_HOME': a}), patch('sys.argv', ['ledger', 'snapshot']), patch('builtins.print'):
                self.assertEqual(ledger.main(), 1)
            record = ledger.load(ledger.storage(Path(a)), 'history.json', [])[-1]
            self.assertIsNone(record['checks']['plugins_configured']['items'])
            self.assertNotIn('secret', json.dumps(record))
            self.assertEqual(record['changes']['plugins_configured']['status'], 'unknown')

if __name__ == '__main__':
    unittest.main()
