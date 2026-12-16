"""4.5.0: пути 2B, unit не от root, sd_notify, миграция не затирает секреты и не рестартует."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import activity
import paths
import storage

DIST = Path(__file__).resolve().parents[1]
UNIT = DIST / 'gemini-assistant.service'
INSTALL = DIST / 'install-update.sh'


class PathDefaultTests(unittest.TestCase):
    def test_canonical_defaults(self):
        self.assertEqual(paths.DEFAULT_DATA_DIR, '/var/lib/gemini-assistant')
        self.assertEqual(paths.DEFAULT_CODE_DIR, '/opt/gemini-assistant')
        self.assertEqual(paths.LEGACY_DATA_DIR, '/root/gemini-assistant')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ASSISTANT_DATA_DIR', None)
            os.environ.pop('ASSISTANT_CODE_DIR', None)
            os.environ.pop('ASSISTANT_DB', None)
            self.assertEqual(paths.data_dir(), Path('/var/lib/gemini-assistant'))
            self.assertEqual(paths.code_dir(), Path('/opt/gemini-assistant'))
            self.assertEqual(
                paths.db_path(),
                Path('/var/lib/gemini-assistant/assistant.sqlite3'),
            )

    def test_env_overrides_defaults(self):
        custom = str(Path(self.root_for_env()) / 'ga-data')
        with patch.dict(os.environ, {'ASSISTANT_DATA_DIR': custom}, clear=False):
            os.environ.pop('ASSISTANT_ENV_FILE', None)
            os.environ.pop('ASSISTANT_DB', None)
            self.assertEqual(paths.data_dir(), Path(custom))
            self.assertEqual(paths.env_file(), Path(custom) / '.env')

    @staticmethod
    def root_for_env() -> Path:
        return Path(tempfile.gettempdir())

    def test_map_legacy_code_before_data_prefix(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ASSISTANT_DATA_DIR', None)
            os.environ.pop('ASSISTANT_CODE_DIR', None)
            self.assertEqual(
                paths.map_legacy_path('/root/gemini-assistant-v4/tools/install-vosk.sh'),
                '/opt/gemini-assistant/tools/install-vosk.sh',
            )
            self.assertEqual(
                paths.map_legacy_path('/root/gemini-assistant/piper'),
                '/var/lib/gemini-assistant/piper',
            )
            self.assertEqual(paths.map_legacy_path('не-путь'), 'не-путь')


class LegacySettingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        storage.DB_PATH = self.root / 'assistant.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def test_rewrites_only_when_new_file_exists(self):
        model = self.root / 'vosk-model-small-ru'
        model.mkdir()
        storage.set_setting('wake_vosk_model', '/root/gemini-assistant/vosk-model-small-ru')
        storage.set_setting('webui_password_hash', 'secret-hash')
        with patch.dict(os.environ, {'ASSISTANT_DATA_DIR': str(self.root)}, clear=False):
            changed = storage.migrate_legacy_path_settings()
        self.assertEqual(changed, 1)
        self.assertEqual(Path(storage.get_setting('wake_vosk_model', '')), model)
        self.assertEqual(storage.get_setting('webui_password_hash', ''), 'secret-hash')

    def test_keeps_legacy_when_target_missing(self):
        old = '/root/gemini-assistant/missing.onnx'
        storage.set_setting('wake_model_path', old)
        with patch.dict(os.environ, {'ASSISTANT_DATA_DIR': str(self.root / 'absent')}, clear=False):
            self.assertEqual(storage.migrate_legacy_path_settings(), 0)
        self.assertEqual(storage.get_setting('wake_model_path', ''), old)


class SystemdNotifyTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop('NOTIFY_SOCKET', None)
        activity._sd_ready_sent = False
        activity._sd_last_ping = 0.0

    def test_noop_without_socket(self):
        os.environ.pop('NOTIFY_SOCKET', None)
        self.assertFalse(activity.sd_notify('READY=1'))

    def test_datagram_ready_and_watchdog(self):
        sent: list[tuple[bytes, str]] = []

        class FakeSock:
            def sendto(self, data: bytes, addr: str) -> None:
                sent.append((data, addr))

            def close(self) -> None:
                return None

        os.environ['NOTIFY_SOCKET'] = '@assistant'
        with patch('activity.socket.AF_UNIX', 1, create=True), \
                patch('activity.socket.socket', return_value=FakeSock()):
            self.assertTrue(activity.sd_notify('READY=1'))
            activity._sd_ready_sent = False
            activity._sd_last_ping = 0.0
            activity.ping_watchdog(ready=True, min_interval=0)
        payloads = [item[0] for item in sent]
        self.assertIn(b'READY=1\n', payloads)
        self.assertIn(b'WATCHDOG=1\n', payloads)
        self.assertEqual(sent[0][1], '\0assistant')


class UnitAndInstallerTests(unittest.TestCase):
    def test_unit_is_non_root_with_watchdog(self):
        text = UNIT.read_text(encoding='utf-8')
        pre = text.split('[Service]', 1)[0]
        service = text.split('[Service]', 1)[1].split('[Install]', 1)[0]
        self.assertIn('StartLimitIntervalSec=300', pre)
        self.assertIn('StartLimitBurst=5', pre)
        self.assertNotRegex(service, r'StartLimit')
        self.assertIn('User=assistant', service)
        self.assertNotRegex(service, r'(?m)^User=root')
        self.assertIn('SupplementaryGroups=audio', service)
        self.assertIn('AmbientCapabilities=CAP_NET_BIND_SERVICE', service)
        self.assertIn('CapabilityBoundingSet=CAP_NET_BIND_SERVICE', service)
        self.assertIn('NoNewPrivileges=yes', service)
        self.assertIn('WatchdogSec=180', service)
        self.assertIn('Type=notify', service)
        self.assertIn('TemporaryFileSystem=/tmp', service)
        self.assertIn('ReadWritePaths=/var/lib/gemini-assistant', service)
        self.assertIn('StateDirectory=gemini-assistant', service)
        self.assertIn('/opt/gemini-assistant/assistant.py', service)
        self.assertNotIn('127.0.0.1', service)

    def test_installer_does_not_restart_or_clobber(self):
        body = INSTALL.read_text(encoding='utf-8')
        self.assertIn('DEST_DIR="/opt/gemini-assistant"', body)
        self.assertIn('DATA_DIR="/var/lib/gemini-assistant"', body)
        self.assertIn('BACKUP_DIR="/var/backups/gemini-assistant"', body)
        self.assertIn('--apply-unit', body)
        self.assertIn('--rollback', body)
        self.assertNotIn('--rollback-root', body)
        self.assertNotIn('--refresh-data', body)
        self.assertNotIn('/home/pi', body)
        self.assertNotIn('mount ', body)
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            if 'systemctl restart' in stripped or 'systemctl start' in stripped:
                self.assertTrue(
                    stripped.startswith(('log ', 'warn ', 'die ')),
                    stripped,
                )
        web = (DIST / 'webui.py').read_text(encoding='utf-8')
        self.assertIn("os.getenv('WEBUI_HOST', '0.0.0.0')", web)


class HealthStillReportsLoopTests(unittest.TestCase):
    def test_ping_updates_audio_loop_stamp(self):
        activity._audio_loop_unix = 0
        activity._sd_last_ping = 0.0
        before = int(__import__('time').time())
        activity.ping_watchdog(min_interval=0)
        import webui
        payload = webui._health_payload()
        self.assertGreaterEqual(payload['audio_loop_unix'], before)
        self.assertIn('version', payload)


if __name__ == '__main__':
    unittest.main()
