import unittest
from response_protocol import extract_model_json


class ResponseProtocolTests(unittest.TestCase):
    def test_non_json_prose_becomes_say(self):
        result = extract_model_json('Сейчас за окном лучше спросить у окна.')
        self.assertIn('окна', result['say'])
        self.assertIsNone(result.get('action'))

    def test_plain_text_response(self):
        result = extract_model_json('{"heard":"Привет","say":"Здравствуйте!","action":null}')
        self.assertEqual(result['say'], 'Здравствуйте!')

    def test_fenced_json_response(self):
        result = extract_model_json('```json\n{"say":"Готово","action":null}\n```')
        self.assertEqual(result['say'], 'Готово')

    def test_empty_response_is_rejected(self):
        with self.assertRaises(ValueError):
            extract_model_json('{"say":"","action":null}')

    def test_unknown_action_is_rejected_before_dispatch(self):
        with self.assertRaises(ValueError):
            extract_model_json('{"say":"","action":{"name":"run_shell","args":{}}}')

    def test_action_arguments_must_be_object(self):
        with self.assertRaises(ValueError):
            extract_model_json('{"say":"","action":{"name":"stop_music","args":[]} }')

    def test_action_only_response_is_allowed(self):
        result = extract_model_json('{"say":"","action":{"name":"stop_music","args":{"room":"hall"}}}')
        self.assertEqual(result['action']['name'], 'stop_music')

    def test_youtube_and_torrent_actions_are_allowed(self):
        result = extract_model_json(
            '{"say":"","action":{"name":"youtube_play","args":{"query":"коты"}}}'
        )
        self.assertEqual(result['action']['name'], 'youtube_play')
        listed = extract_model_json('{"say":"","action":{"name":"torrent_list","args":{}}}')
        self.assertEqual(listed['action']['name'], 'torrent_list')

    def test_transfer_music_is_allowed(self):
        result = extract_model_json(
            '{"say":"","action":{"name":"transfer_music","args":{"room":"kitchen","from_room":"hall"}}}'
        )
        self.assertEqual(result['action']['name'], 'transfer_music')
        self.assertEqual(result['action']['args']['room'], 'kitchen')


if __name__ == '__main__':
    unittest.main()
