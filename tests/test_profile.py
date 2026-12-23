"""Offline Windows unit tests. Uses no installed Codex or actual credentials."""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import launch
import picker
import vault


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT / 'tests', prefix='isolated-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data = self.base / vault.NAME
        self.cfg = vault.settings('https://relay.example/v1/', 'Test', ['model-a'], 'dummy-only-for-tests')

    def test_dpapi_and_binding(self):
        vault.save(self.data, self.cfg)
        self.assertEqual(self.cfg, vault.load(self.data))
        encrypted = (self.data / vault.FILENAME).read_bytes()
        self.assertNotIn(self.cfg['key'].encode(), encrypted)
        with self.assertRaises(ValueError):
            vault.save(self.data, dict(self.cfg, base_url='https://other.example/v1'))
        vault.save(self.data, dict(self.cfg, key='rotated'))
        self.assertEqual((self.data / 'previous.dpapi').read_bytes(), encrypted)
        self.assertEqual(vault.load(self.data)['key'], 'rotated')

    def test_existing_history_without_keys(self):
        (self.data / 'home').mkdir(parents=True)
        with self.assertRaises(ValueError):
            vault.save(self.data, self.cfg)

    def test_validation(self):
        for url in ['http://relay.example', 'https://x:y@relay.example',
                    'https://relay.example/?token=x', 'https://relay.example/v1/responses',
                    'https://relay.example/#x', 'https://relay.example/../x',
                    'https://relay.example/\r\nHost: other', 'https://relay.example:99999']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                vault.validate_url(url)
        for args in [('OpenAI', ['a'], 'x'), ('Test', [], 'x'), ('Test', ['a@b'], 'x'),
                     ('Test', ['a'], 'two\nlines')]:
            with self.assertRaises(ValueError):
                vault.settings('https://relay.example', *args)

    def test_isolated_child_environment(self):
        current = {'CODEX_HOME':'existing', 'CODEX_CLI_PATH':'other', 'OPENAI_API_KEY':'dummy',
                   'OPENAI_BASE_URL':'https://other.example', 'CRS_REVIEW':'1', 'PICKER_RUN_ID':'existing'}
        with patch.dict(os.environ, current):
            child = launch.environment(self.data, 'cli.exe', 'host.exe')
            self.assertEqual(os.environ['CODEX_HOME'], 'existing')
        self.assertEqual(child['CODEX_HOME'], str(self.data/'home'))
        self.assertEqual(child['CODEX_CLI_PATH'], 'host.exe')
        self.assertFalse({'OPENAI_API_KEY','OPENAI_BASE_URL','PICKER_RUN_ID'} & child.keys())
        self.assertEqual(child['CRS_REVIEW'], '0')
        self.assertEqual(child['CRS_ARCHIVE_RECOVERY'], '0')

    def test_chromium_and_electron_use_the_same_private_profile(self):
        root = self.base / 'directory with spaces' / vault.NAME
        child = launch.environment(root, 'cli.exe', 'host.exe')
        entry = self.base / 'desktop.exe'
        self.assertEqual(child['CODEX_ELECTRON_USER_DATA_PATH'], str(root / 'desktop'))
        self.assertEqual(launch.desktop_command(entry, child),
                         [entry, '--user-data-dir=' + str(root / 'desktop')])
        with self.assertRaises(KeyError):
            launch.desktop_command(entry, {})

    def test_duplicate_desktop(self):
        app = self.base/'ChatGPT.exe'
        host = self.base/'PickerHost.exe'
        def row(pid, parent, path, **extra):
            fields = dict(id=pid, parent=parent, path=str(path), name=path.name,
                          child=False, update=False, server=False, known=True, started=pid)
            fields.update(extra)
            return fields
        desktop = row(1,0,app,update=True)
        self.assertIn(1,launch.blockers([desktop],app,host))
        workers = [row(2,1,host,server=True),row(3,2,self.base/'python.exe',server=True)]
        self.assertEqual(list(launch.blockers([desktop]+workers,app,host)),[1])
        self.assertEqual(list(launch.blockers(workers,app,host)),[2])

    def test_gateway_rejects_invalid_identity(self):
        gate = picker.create_gate(self.cfg)
        try:
            self.assertEqual(gate.server_address[0], '127.0.0.1')
            self.assertFalse(gate.voice)
            self.assertNotIn(self.cfg['key'], json.dumps(picker.relay_config(gate)))
            gate.allowed.add('known')
            headers = {'Authorization':'Bearer crs-local', 'X-Route-Key':gate.key, 'thread-id':'known'}
            with patch.object(gate, 'connect', side_effect=AssertionError('unexpected upstream')) as connect:
                for diff in [{'Authorization':'Bearer different'}, {'X-Route-Key':'wrong'},
                             {'thread-id':'other'}, {'Origin':'https://example.org'},
                             {'Cookie':'ignored'}, {'ChatGPT-Account-ID':'ignored'}]:
                    c = http.client.HTTPConnection(*gate.server_address, timeout=4)
                    try:
                        c.request('POST','/responses',body=b'{}',headers={**headers,**diff})
                        self.assertEqual(c.getresponse().status,400)
                    finally:
                        c.close()
                connect.assert_not_called()
        finally:
            gate.shutdown()
            gate.server_close()


if __name__ == '__main__':
    unittest.main()
