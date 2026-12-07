from types import SimpleNamespace
import unittest


class ProvenanceTests(unittest.TestCase):
    def test_agent_inventory_reports_tools_as_observed_not_policy(self):
        from gateway.session_local_inventory import agent_inventory
        agent = SimpleNamespace(tools=[{'function': {'name': 'terminal'}}])
        from unittest.mock import patch
        with patch('gateway.session_local_inventory._grouped', return_value={'other': ['terminal']}):
            info = agent_inventory(agent)
        self.assertEqual(info.get('tools_provenance'), 'resident_agent')
        self.assertIn('terminal', sum(info['tools'].values(), []))

    def test_missing_tool_list_is_unknown(self):
        from gateway.session_local_inventory import agent_inventory
        info = agent_inventory(SimpleNamespace())
        self.assertEqual(info.get('tools_provenance'), 'unknown')

    def test_grouping_error_is_unknown_not_loaded(self):
        from gateway.session_local_inventory import agent_inventory
        from unittest.mock import patch
        agent = SimpleNamespace(tools=[{'function': {'name': 'terminal'}}])
        with patch('gateway.session_local_inventory._grouped', side_effect=ValueError):
            info = agent_inventory(agent)
        self.assertEqual(info['tools_provenance'], 'unknown')
        self.assertNotIn('tools', info)
