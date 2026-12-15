import tempfile
import unittest
from pathlib import Path

import storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage.DB_PATH = Path(self.tmp.name) / 'test.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def test_settings_and_turns_persist(self):
        storage.set_setting('model_mode', 'groq')
        storage.add_turn('user', 'Привет')
        self.assertEqual(storage.get_setting('model_mode', 'auto'), 'groq')
        self.assertEqual(storage.recent_turns(1)[0]['content'], 'Привет')

    def test_clear_topic_keeps_explicit_memories(self):
        storage.add_turn('user', 'текущая тема')
        storage.save_memory('важный факт')
        storage.save_summary(1, 'старое резюме')
        storage.clear_current_topic()
        self.assertEqual(storage.recent_turns(10), [])
        self.assertEqual(storage.latest_summary(), '')
        self.assertEqual(storage.find_memories('', 5), ['важный факт'])

    def test_database_connection_is_closed_after_operation(self):
        with storage._db() as con:
            self.assertIsNotNone(con.execute('SELECT 1').fetchone())
        with self.assertRaises(Exception):
            con.execute('SELECT 1')


if __name__ == '__main__':
    unittest.main()
