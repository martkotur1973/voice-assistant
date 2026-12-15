import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import music_lms
import webui


class WebUiUrlparseTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {'WEBUI_HANDLER_TEST': '1'})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def _get(self, path):
        h = webui.Handler.__new__(webui.Handler)
        h.path = path
        h.headers = {}
        out = {}
        h._json = lambda code, obj: out.update(code=code, obj=obj)
        h._send = lambda code, body, ct: out.update(code=code, obj=body)
        h.do_GET()
        return out

    def test_root_page_has_no_unbound_local(self):
        out = self._get('/')
        self.assertEqual(out['code'], 200)

    def test_playlist_search_parses_query(self):
        with patch('music_lms.search_playlists', return_value=[]) as sp:
            out = self._get('/api/playlists/search?q=daily')
        self.assertEqual(out['code'], 200, out)
        sp.assert_called_once_with('daily')


JIVE_MIXES = {'item_loop': [
    {'text': 'My Daily Discovery\nfresh', 'presetParams': {'favorites_url': 'tidal://mix:0164a8c4e1b2f'},
     'actions': {'go': {'params': {'item_id': 'abc.0'}}}},
    {'text': 'My Mix 1', 'presetParams': {'favorites_url': 'tidal://mix:00a1b2c3'}},
]}


class TidalMixTests(unittest.TestCase):
    def test_mixes_found_in_preset_params(self):
        with patch.object(music_lms, '_any_playerid', return_value='p'), \
             patch.object(music_lms, '_post', side_effect=lambda pid, *cmd: JIVE_MIXES if 'menu:home_heroes_mix' in cmd else {}):
            mixes = music_lms._list_lms_tidal_mixes()
        self.assertEqual([m['id'] for m in mixes], ['0164a8c4e1b2f', '00a1b2c3'])
        self.assertEqual(mixes[0]['label'], 'My Daily Discovery')
        self.assertEqual(mixes[0]['play_url'], 'tidal://mix:0164a8c4e1b2f')

    def test_voice_synonyms_match(self):
        self.assertGreaterEqual(music_lms._match_score('дейли дискавери', 'My Daily Discovery'), 2)
        self.assertGreaterEqual(music_lms._match_score('my daily discovery', 'My Daily Discovery'), 3)
        self.assertEqual(music_lms._match_score('джаз', 'My Daily Discovery'), 0)

    def test_play_music_playlist_uses_mix(self):
        mix = {'source': 'lms', 'kind': 'mix', 'id': 'abc123', 'label': 'My Daily Discovery',
               'play_url': 'tidal://mix:abc123'}
        hall = music_lms.ROOMS['hall']['playerid']
        calls = []

        def post(pid, *cmd):
            calls.append(cmd)
            if cmd[:1] == ('players',):
                return {'players_loop': [{'playerid': hall}]}
            if cmd[:1] == ('status',):
                return {'playlist_tracks': 30}
            return {}
        with patch.object(music_lms, '_post', side_effect=post), \
             patch.object(music_lms, 'find_mix', return_value=mix), \
             patch.object(music_lms, '_load_playlist_aliases', return_value={}):
            msg = music_lms.play_music('My Daily Discovery', kind='playlist', room='зал')
        self.assertIn('Включил', msg)
        self.assertIn(('playlist', 'play', 'tidal://mix:abc123'), calls)


class TidalSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / 'tidal-session.json'
        self.p = patch.object(music_lms, 'SESSION_FILE', self.file)
        self.p.start()
        music_lms.reset_tidal_session()

    def tearDown(self):
        self.p.stop()
        music_lms.reset_tidal_session()
        self.tmp.cleanup()

    def test_failure_is_not_cached_forever(self):
        self.assertIsNone(music_lms._get_tidal_session())
        sentinel = object()
        self.file.write_text('{}')
        with patch.object(music_lms, '_load_tidal_session_from_file', return_value=(sentinel, '')), \
             patch.object(music_lms, '_persist_tidal_session'):
            # файл появился (новый mtime) -> повторная попытка сразу
            self.assertIs(music_lms._get_tidal_session(), sentinel)

    def test_status_reports_missing_file(self):
        st = music_lms.tidal_status()
        self.assertFalse(st['ok'])
        self.assertFalse(st['file_exists'])


class RoomAliasReplyTests(unittest.TestCase):
    def test_volume_reply_uses_alias(self):
        office = music_lms.ROOMS['office']['playerid']
        settings = {'lms_alias_office': 'кабинет'}
        with patch.object(music_lms, '_setting', side_effect=lambda k, d='': settings.get(k, d)), \
             patch.object(music_lms, '_post', return_value={'players_loop': [{'playerid': office}]}):
            msg = music_lms.set_music_volume(30, room='кабинет')
        self.assertEqual(msg, 'Громкость 30 процентов — кабинет.')

    def test_custom_alias_resolves_room(self):
        settings = {'lms_alias_office': 'студия'}
        with patch.object(music_lms, '_setting', side_effect=lambda k, d='': settings.get(k, d)):
            self.assertEqual(music_lms.resolve_room('студия')[0], 'office')


if __name__ == '__main__':
    unittest.main()
