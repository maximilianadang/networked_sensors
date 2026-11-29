"""Startup URLs reflect the bind address; no discovery changes network state."""
import json
import subprocess
import unittest
from unittest.mock import Mock, patch

import network_access as access
from pathlib import Path


CONNECTED = {'state': 'Running', 'addresses': ['100.75.185.124', 'fd7a::123'],
             'name': 'thinkpad.example.ts.net'}


class AccessTests(unittest.TestCase):
    def test_wildcard_prints_usable_urls_and_client_requirement(self):
        with patch.object(access, 'tailscale_status', return_value=CONNECTED), \
             patch.object(access, 'network_addresses', return_value=['10.77.0.2', '100.75.185.124']):
            message = access.startup_message('0.0.0.0', 8000)
        self.assertIn('This computer: http://127.0.0.1:8000/', message)
        self.assertIn('Local network: http://10.77.0.2:8000/', message)
        self.assertIn('Other computer via Tailscale: http://100.75.185.124:8000/', message)
        self.assertIn('http://thinkpad.example.ts.net:8000/', message)
        self.assertIn('permitted to access', message)
        self.assertNotIn('http://0.0.0.0', message)
        self.assertNotIn('Local network: http://100.75.', message)
        self.assertNotIn('fd7a::123', message)

    def test_specific_interface_does_not_advertise_unreachable_tailscale_url(self):
        for host in ('127.0.0.1', 'localhost', '10.77.0.2'):
            with self.subTest(host=host), patch.object(access, 'tailscale_status', return_value=CONNECTED):
                message = access.startup_message(host, 8001)
                self.assertIn(f'This computer: http://{host}:8001/', message)
                self.assertNotIn('Other computer via Tailscale:', message)
                self.assertIn('--share', message)
        with patch.object(access, 'tailscale_status', return_value=CONNECTED):
            message = access.startup_message('100.75.185.124', 8001)
        self.assertIn('Other computer via Tailscale: http://100.75.185.124:8001/', message)

    def test_missing_offline_or_logged_out_tailscale_keeps_local_access(self):
        for state in ('not installed', 'Stopped', 'NeedsLogin', 'offline', 'unavailable'):
            with self.subTest(state=state), \
                 patch.object(access, 'tailscale_status', return_value=dict(state=state, addresses=[], name='')), \
                 patch.object(access, 'network_addresses', return_value=[]):
                message = access.startup_message('0.0.0.0', 8000)
                self.assertIn('http://127.0.0.1:8000/', message)
                self.assertIn('Tailscale: '+state, message)
                self.assertNotIn('Other computer via Tailscale:', message)

    def test_tailscale_inspection_is_bounded_read_only_and_uses_only_self(self):
        payload = dict(BackendState='Running', Self=dict(Online=True, DNSName='thinkpad.example.ts.net.',
                      TailscaleIPs=CONNECTED['addresses']), Peer={'private': 'not shown'})
        with patch.object(access.shutil, 'which', return_value='/bin/tailscale'), \
             patch.object(access.subprocess, 'run', return_value=Mock(stdout=json.dumps(payload))) as run:
            self.assertEqual(access.tailscale_status(), CONNECTED)
        self.assertEqual(run.call_args.args[0], ['/bin/tailscale', 'status', '--json'])
        self.assertEqual(run.call_args.kwargs['timeout'], 2)
        payload['Self']['Online'] = False
        with patch.object(access.shutil, 'which', return_value='/bin/tailscale'), \
             patch.object(access.subprocess, 'run', return_value=Mock(stdout=json.dumps(payload))):
            self.assertEqual(access.tailscale_status()['state'], 'offline')

    def test_failed_or_malformed_tailscale_detection_does_not_break_startup(self):
        for value in ('not-json', '[]', '{"Self":{"TailscaleIPs":42}}'):
            with self.subTest(value=value), patch.object(access.shutil, 'which', return_value='tailscale'), \
                 patch.object(access.subprocess, 'run', return_value=Mock(stdout=value)):
                self.assertIn('unavailable', access.tailscale_status()['state'])
        with patch.object(access.shutil, 'which', return_value='tailscale'), \
             patch.object(access.subprocess, 'run', side_effect=subprocess.TimeoutExpired('tailscale', 2)):
            self.assertIn('unavailable', access.tailscale_status()['state'])
        with patch.object(access.shutil, 'which', return_value=None):
            self.assertEqual(access.tailscale_status()['state'], 'not installed')

    def test_interface_detection_filters_unusable_and_duplicate_addresses(self):
        payload = [dict(addr_info=[dict(family='inet', local=ip) for ip in
                   ('127.0.0.1', '10.77.0.2', '10.77.0.2', '169.254.1.1', '0.0.0.0')])]
        with patch.object(access.shutil, 'which', return_value='ip'), \
             patch.object(access.subprocess, 'run', return_value=Mock(stdout=json.dumps(payload))):
            self.assertEqual(access.network_addresses(), ['10.77.0.2'])

    def test_socket_fallback_on_platform_without_ip_command(self):
        route = Mock()
        route.__enter__ = Mock(return_value=route)
        route.__exit__ = Mock(return_value=False)
        route.getsockname.return_value = ('192.168.1.10', 12345)
        with patch.object(access.shutil, 'which', return_value=None), \
             patch.object(access.socket, 'getaddrinfo', return_value=[(None, None, None, None, ('127.0.0.1', 0))]), \
             patch.object(access.socket, 'socket', return_value=route):
            self.assertEqual(access.network_addresses(), ['192.168.1.10'])
        route.send.assert_not_called()
        route.sendto.assert_not_called()

    def test_explicit_share_requires_connected_ipv4_and_never_falls_back(self):
        self.assertEqual(access.tailscale_host(CONNECTED),
                         ('100.75.185.124', 'thinkpad.example.ts.net'))
        for state in ('Stopped', 'NeedsLogin', 'Starting', 'offline', 'not installed', 'unavailable'):
            with self.subTest(state=state), self.assertRaises(ValueError):
                access.tailscale_host(dict(CONNECTED, state=state))
        with self.assertRaisesRegex(ValueError, 'no IPv4'):
            access.tailscale_host(dict(CONNECTED, addresses=['fd7a::123']))

    def test_relay_report_preserves_authentication_on_all_access_links(self):
        message = access.startup_message('100.75.185.124', 8766, label='ZED console',
                                        local_port=8765, query='mode=live',
                                        fragment='token=private', status=CONNECTED)
        self.assertIn('This computer: http://127.0.0.1:8765/?mode=live#token=private', message)
        self.assertIn('via Tailscale: http://100.75.185.124:8766/?mode=live#token=private', message)
        self.assertIn('http://thinkpad.example.ts.net:8766/?mode=live#token=private', message)
        self.assertIn('ZED console is running.', message)
        self.assertNotIn('Local network:', message)

    def test_explicit_lan_relay_reports_its_bound_address_only(self):
        message = access.startup_message('10.77.0.2', 8766, local_port=8765, status=CONNECTED)
        self.assertIn('Local network: http://10.77.0.2:8766/', message)
        self.assertNotIn('Other computer via Tailscale:', message)

    def test_ipv6_url_is_bracketed(self):
        self.assertEqual(access.browser_url('fd7a::123', 8000), 'http://[fd7a::123]:8000/')

    def test_invalid_ips_and_hostnames_do_not_get_advertised(self):
        for addresses, name in [(['not-an-ip'], 'valid.example.ts.net'),
                                (['100.75.185.124'], 'bad name:8766')]:
            payload = dict(BackendState='Running', Self=dict(Online=True,
                           TailscaleIPs=addresses, DNSName=name))
            with self.subTest(payload=payload), patch.object(access.shutil, 'which', return_value='tailscale'), \
                 patch.object(access.subprocess, 'run', return_value=Mock(stdout=json.dumps(payload))):
                self.assertIn('unavailable', access.tailscale_status()['state'])

    def test_repository_copies_match_when_both_checkouts_are_present(self):
        root = Path(__file__).resolve().parents[1]
        name = 'zed-x-one-rig' if root.name == 'networked_sensors' else 'networked_sensors'
        sibling = root.parent / name
        if not (sibling / 'network_access.py').exists():
            self.skipTest('Standalone checkout; sibling repository is not required')
        for relative in ('network_access.py', 'tests/test_network_access.py'):
            with self.subTest(path=relative):
                self.assertEqual((root / relative).read_bytes(), (sibling / relative).read_bytes(),
                                 'Keep the independent networking implementations byte-for-byte identical')
