import unittest
from unittest.mock import patch

import music_lms


class RoomRoutingTests(unittest.TestCase):
    def test_only_three_approved_rooms_are_resolved(self):
        self.assertEqual(music_lms.resolve_room('зал')[0], 'hall')
        self.assertEqual(music_lms.resolve_room('кухня')[0], 'kitchen')
        self.assertEqual(music_lms.resolve_room('в кабинете')[0], 'office')
        self.assertEqual(music_lms.resolve_room('Tv zal'), (None, None))
        self.assertEqual(music_lms.resolve_room(''), (None, None))

    def test_room_resolver_rejects_non_string_input(self):
        for value in (None, 123, [], {}):
            with self.subTest(value=value):
                self.assertEqual(music_lms.resolve_room(value), (None, None))

    @patch.object(music_lms, '_post')
    def test_missing_room_never_calls_lms(self, post):
        with patch.object(music_lms, 'default_room', return_value=None):
            result = music_lms.dispatch('stop_music', {})
        self.assertIn('На какой колонке', result)
        post.assert_not_called()

    @patch.object(music_lms, '_post')
    def test_unknown_argument_is_rejected_before_lms(self, post):
        result = music_lms.dispatch('stop_music', {'room': 'hall', 'playerid': 'arbitrary'})
        self.assertIn('неподдерживаемые параметры', result)
        post.assert_not_called()

    @patch.object(music_lms, '_post')
    def test_bad_volume_is_rejected_before_lms(self, post):
        for value in (True, -1, 101, 'громко'):
            with self.subTest(value=value):
                result = music_lms.dispatch('set_music_volume', {'room': 'hall', 'percent': value})
                self.assertIn('целым числом', result)
        post.assert_not_called()

    @patch.object(music_lms, 'set_music_volume', return_value='ok')
    def test_float_volume_is_coerced(self, set_vol):
        result = music_lms.dispatch('set_music_volume', {'room': 'hall', 'percent': 50.0})
        self.assertEqual(result, 'ok')
        set_vol.assert_called_once_with(percent=50, room='hall')

    @patch.object(music_lms, '_post')
    def test_play_does_not_power_on_when_search_finds_nothing(self, post):
        post.side_effect = [
            {'players_loop': [{'playerid': music_lms.ROOMS['hall']['playerid'], 'name': music_lms.ROOMS['hall']['name']}]},
            {'tracks_loop': []},
        ]
        with patch.object(music_lms, '_get_tidal_session', return_value=None):
            result = music_lms.play_music('неизвестный трек', room='hall')
        self.assertIn('TIDAL-сессия недоступна', result)
        commands = [call.args[1:] for call in post.call_args_list]
        self.assertEqual(commands, [
            ('players', 0, 50), ('search', 0, 5, 'term:неизвестный трек')
        ])

    @patch.object(music_lms, '_post')
    def test_play_powers_on_only_after_search_match(self, post):
        post.side_effect = [
            {'players_loop': [{'playerid': music_lms.ROOMS['hall']['playerid'], 'name': music_lms.ROOMS['hall']['name']}]},
            {'tracks_loop': [{'track_id': 123, 'track': 'Test Track'}]},
            {}, {},
        ]
        result = music_lms.play_music('Test Track', room='hall')
        self.assertIn('Test Track', result)
        commands = [call.args[1:] for call in post.call_args_list]
        self.assertEqual(commands[1], ('search', 0, 5, 'term:Test Track'))
        self.assertEqual(commands[2], ('power', 1))

    def test_dispatch_rejects_non_dict_args(self):
        self.assertIn('разобрать параметры', music_lms.dispatch('stop_music', None))

    def test_dispatch_rejects_non_string_command_name(self):
        self.assertIn('не поддерживается', music_lms.dispatch([], {'room': 'hall'}))

    def test_direct_play_rejects_non_string_query(self):
        self.assertIn('Не расслышал', music_lms.play_music(123, room='hall'))


if __name__ == '__main__':
    unittest.main()
