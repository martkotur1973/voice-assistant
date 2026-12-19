"""Регрессия 4.4.0-fix1: health audio_loop, unit StartLimit, локальный backup-script."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import activity
import webui

DIST = Path(__file__).resolve().parents[1]
BACKUP_SH = DIST / 'tools' / 'backup-data.sh'
UNIT_MAIN = DIST / 'gemini-assistant.service'


class HealthAudioLoopTests(unittest.TestCase):
    def setUp(self):
        activity._audio_loop_unix = 0  # noqa: SLF001 — тест сброса метки

    def test_health_default_zero(self):
        payload = webui._health_payload()
        self.assertIn('audio_loop_unix', payload)
        self.assertEqual(payload['audio_loop_unix'], 0)

    def test_health_after_touch(self):
        before = int(__import__('time').time())
        activity.touch_audio_loop()
        payload = webui._health_payload()
        self.assertGreaterEqual(payload['audio_loop_unix'], before)
        ts2 = payload['audio_loop_unix']
        activity.touch_audio_loop()
        self.assertGreaterEqual(webui._health_payload()['audio_loop_unix'], ts2)


class SystemdUnitTests(unittest.TestCase):
    def test_start_limit_in_unit_section(self):
        text = UNIT_MAIN.read_text(encoding='utf-8')
        pre_service = text.split('[Service]')[0]
        self.assertIn('StartLimitIntervalSec=300', pre_service)
        self.assertIn('StartLimitBurst=5', pre_service)
        service_block = text.split('[Service]', 1)[1].split('[Install]')[0]
        self.assertNotRegex(service_block, r'StartLimit')


class BackupScriptTests(unittest.TestCase):
    def test_no_nas_mount_guards(self):
        body = BACKUP_SH.read_text(encoding='utf-8')
        self.assertNotIn('BACKUP_NAS_DIR', body)
        self.assertNotIn('mountpoint', body)
        self.assertIn('BACKUP_LOCAL_DIR', body)
        self.assertIn('assistant.sqlite3.backup', body)

    def test_backup_service_description_local(self):
        svc = (DIST / 'gemini-assistant-backup.service').read_text(encoding='utf-8')
        self.assertRegex(svc, re.compile(r'local|локальн', re.I))
        self.assertNotRegex(svc, re.compile(r'\bNAS\b'))


if __name__ == '__main__':
    unittest.main()