import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rsi_cli.resource.pool import (
    acquire,
    list_resources,
    refresh,
    register_node,
    release,
    status,
)
from rsi_cli.resource.probe import parse_clock_info, parse_hy_smi


class TestResourcePool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'resources.db'
        register_node(self.state, 'nmz16', 'nmz16', 'BW1101', 96, 8, 1350)
        register_node(self.state, 'nmz18', 'nmz18', 'BW1101', 64, 8, 1350)

    def probe(self, entry):
        self.assertNotIn('container', entry)
        return {'healthy': entry['node'] == 'nmz16', 'gpu_count': 8, 'free_gpus': 8, 'gpu_ids': list(range(8))}

    def test_refresh_list_acquire_release(self):
        result = refresh(self.state, probe=self.probe, now=100)
        self.assertEqual(result['count'], 2)
        self.assertEqual([r['status'] for r in list_resources(self.state, now=100)['resources']], ['available', 'unhealthy'])
        lease = acquire(self.state, {'gpu_model': 'BW1101', 'memory_gb': 96, 'gpu_count': 8, 'lock_mhz': 1350}, owner='verify', ttl=30, now=100)
        self.assertEqual(lease['node'], 'nmz16')
        self.assertEqual(status(self.state, now=100)['leases'][0]['lease_id'], lease['lease_id'])
        self.assertEqual(list_resources(self.state, now=100)['resources'][0]['status'], 'reserved')
        release(self.state, lease['lease_id'], owner='verify', now=100)
        self.assertEqual(list_resources(self.state, now=100)['resources'][0]['status'], 'available')

    @patch('rsi_cli.resource.probe.run_host')
    def test_node_probe_without_container(self, run_host):
        def respond(node, cmd, timeout):
            self.assertNotIn('docker', cmd)
            if 'showproductname' in cmd:
                output = 'BW1101' if node == 'nmz16' else 'BW1000'
            elif 'showperflevel' in cmd:
                output = 'manual 1350 MHz'
            else:
                output = '\n'.join(f'{i} 35 120 0% 0% 1% 100W' for i in range(8))
            return subprocess.CompletedProcess(cmd, 0, output)

        run_host.side_effect = respond
        first, second = refresh(self.state)['resources']
        self.assertEqual(first['status'], 'available')
        self.assertEqual(first['free_gpus'], 8)
        self.assertEqual(second['reason'], 'gpu model mismatch')
        self.assertEqual(second['status'], 'unhealthy')

    def test_parse_hy_smi_and_clock(self):
        free_out = '\n'.join(f'{i} 35 120 0% 0% 0% 100W' for i in range(8))
        self.assertTrue(parse_hy_smi(free_out)['ok'])
        busy_out = free_out.replace('3 35 120 0% 0% 0%', '3 35 120 0% 0% 42%')
        self.assertFalse(parse_hy_smi(busy_out)['ok'])
        self.assertIn('HCU3=42%', parse_hy_smi(busy_out)['reason'])
        self.assertFalse(parse_clock_info('GPU 0: auto\n1200 MHz', expected_mhz=1350)['ok'])
        self.assertFalse(parse_clock_info('GPU 0: manual\n1200 MHz', expected_mhz=1350)['ok'])
        self.assertTrue(parse_clock_info('GPU 0: manual\n1350 MHz', expected_mhz=1350)['ok'])

    def test_expired_lease_is_reclaimed(self):
        refresh(self.state, probe=self.probe, now=100)
        acquire(self.state, {'node': 'nmz16'}, ttl=10, now=100)
        self.assertEqual(list_resources(self.state, now=109)['resources'][0]['status'], 'reserved')
        self.assertEqual(list_resources(self.state, now=110)['resources'][0]['status'], 'available')
        self.assertEqual(status(self.state, now=110)['leases'], [])
