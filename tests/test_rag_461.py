"""Регрессия 4.6.1: бюджет HTTP RAG, persona Groq, reasoning не ответ."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import types
import unittest
from unittest.mock import patch

import rag_client


class HttpBudgetTests(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def test_slow_drip_respects_total_budget(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn = None
            try:
                conn, _ = srv.accept()
                conn.recv(65536)
                conn.sendall(
                    b'HTTP/1.1 200 OK\r\n'
                    b'Content-Type: application/json\r\n'
                    b'Content-Length: 40\r\n\r\n'
                )
                for _ in range(40):
                    time.sleep(0.25)
                    try:
                        conn.sendall(b'x')
                    except OSError:
                        break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
                try:
                    srv.close()
                except OSError:
                    pass

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        os.environ['RAG_ENABLED'] = '1'
        os.environ['RAG_MCP_URL'] = f'http://127.0.0.1:{port}/mcp'
        os.environ['RAG_TOKEN'] = 'test-token-32-bytes-minimum-xx'
        started = time.monotonic()
        self.assertIsNone(rag_client.search('q'))
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 2.4)
        self.assertLess(elapsed, 4.6)


class GroqPassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys

        if 'assistant' not in sys.modules:
            import atexit
            import tempfile
            from pathlib import Path

            cls._tmp = tempfile.TemporaryDirectory(prefix='gemini-461-')
            atexit.register(cls._tmp.cleanup)
            os.environ['ASSISTANT_DB'] = str(Path(cls._tmp.name) / 'test.sqlite3')
            os.environ.pop('GEMINI_API_KEY', None)
            sd = types.ModuleType('sounddevice')
            sd.play = lambda *a, **k: None
            sd.wait = lambda *a, **k: None
            sd.InputStream = object
            sys.modules['sounddevice'] = sd
            oww = types.ModuleType('openwakeword')
            oww_model = types.ModuleType('openwakeword.model')

            class DummyWakeModel:
                def __init__(self, *a, **k):
                    pass

                def reset(self):
                    pass

                def predict(self, audio):
                    return {'hey_jarvis': 0.0}

            oww_model.Model = DummyWakeModel
            sys.modules['openwakeword'] = oww
            sys.modules['openwakeword.model'] = oww_model
            google = types.ModuleType('google')
            sys.modules['google'] = google
            sys.modules.pop('google.genai', None)
            sys.modules.pop('google.genai.types', None)
        import storage
        import assistant
        cls.storage = storage
        cls.assistant = assistant

    def tearDown(self):
        self.storage.set_setting('persona_gemini', '')
        self.storage.set_setting('persona_groq', '')

    def test_second_pass_uses_groq_persona(self):
        self.storage.set_setting('persona_gemini', 'Ты дворецкий.')
        self.storage.set_setting('persona_groq', 'Ты пират.')
        captured: dict = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured['system'] = json['messages'][0]['content']
            return types.SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    'choices': [{
                        'message': {
                            'content': '{"heard":"q","say":"по документу","action":null}',
                            'reasoning': 'скрытое рассуждение модели',
                        },
                    }],
                },
            )

        with patch.object(self.assistant, 'GROQ_API_KEY', 'test-key'), \
             patch.object(self.assistant.requests, 'post', side_effect=fake_post):
            say = self.assistant._rag_second_pass('Groq', 'вопрос', '<<<RAG_DATA>>>\nфрагментов нет\n<<<END_RAG_DATA>>>')
        self.assertEqual(say, 'по документу')
        self.assertTrue(captured['system'].startswith('Ты пират.'))
        self.assertNotIn('дворецкий', captured['system'])
        self.assertNotIn('скрытое рассуждение', say or '')

    def test_empty_content_does_not_use_reasoning(self):
        self.assertEqual(
            self.assistant.groq_message_content({
                'content': '',
                'reasoning': 'надо ответить привет',
                'reasoning_content': 'ещё мысль',
            }),
            '',
        )
        fake = types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                'choices': [{
                    'message': {
                        'content': '',
                        'reasoning': '{"say":"из reasoning","action":null}',
                    },
                }],
            },
        )
        with patch.object(self.assistant, 'GROQ_API_KEY', 'test-key'), \
             patch.object(self.assistant.requests, 'post', return_value=fake):
            with self.assertRaises(RuntimeError):
                self.assistant._groq_reply('привет', 'контекст')
            self.assertIsNone(
                self.assistant._rag_second_pass(
                    'Groq', 'вопрос', '<<<RAG_DATA>>>\nфрагментов нет\n<<<END_RAG_DATA>>>',
                )
            )

    def test_think_block_stripped_from_content(self):
        text = self.assistant.groq_message_content({
            'content': '<think>секрет</think>{"say":"видимый","action":null}',
            'reasoning': 'не брать',
        })
        self.assertNotIn('секрет', text)
        self.assertIn('видимый', text)
        parsed = json.loads(text)
        self.assertEqual(parsed['say'], 'видимый')
