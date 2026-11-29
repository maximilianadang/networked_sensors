"""The dashboard adapter uses the common sharing policy before starting workers."""
import contextlib
import io
import unittest
from unittest.mock import patch

import dashboard


class DashboardAccessTests(unittest.TestCase):
    def run_mocked(self, arguments, status):
        with patch.object(dashboard, 'tailscale_status', return_value=status) as discovery, \
             patch.object(dashboard, 'DashboardRuntime') as runtime, \
             patch.object(dashboard, 'DashboardServer') as server, \
             contextlib.redirect_stderr(io.StringIO()) as output:
            server.return_value.__enter__.return_value.serve_forever.side_effect = KeyboardInterrupt
            result = dashboard.main(arguments)
        discovery.assert_called_once()
        return result, runtime, server, output.getvalue()

    def test_share_binds_only_to_tailscale_and_prints_its_address(self):
        result, runtime, server, output = self.run_mocked(['--share'], {
            'state': 'Running', 'addresses': ['100.75.185.124'], 'name': 'thinkpad.example.ts.net'})
        self.assertEqual(result, 0)
        self.assertEqual(server.call_args.args[0], ('100.75.185.124', 8000))
        self.assertIn('Other computer via Tailscale: http://100.75.185.124:8000/', output)
        runtime.return_value.stop.assert_called_once()

    def test_disconnected_share_fails_before_creating_runtime(self):
        result, runtime, server, output = self.run_mocked(['--share'], {
            'state': 'NeedsLogin', 'addresses': [], 'name': ''})
        self.assertEqual(result, 2)
        runtime.assert_not_called()
        server.assert_not_called()
        self.assertIn('Connect/sign in', output)

    def test_local_launch_does_not_require_tailscale(self):
        result, _, server, output = self.run_mocked(['--host', '127.0.0.1'], {
            'state': 'not installed', 'addresses': [], 'name': ''})
        self.assertEqual(result, 0)
        self.assertEqual(server.call_args.args[0], ('127.0.0.1', 8000))
        self.assertIn('This computer: http://127.0.0.1:8000/', output)
