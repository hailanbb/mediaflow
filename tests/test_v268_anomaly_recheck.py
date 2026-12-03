"""异常智能核对的期段编号边界与普通重查入口回归。"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
import test_v2551_review_closure as f
from app.api import tasks
from app.services.post_download_review import unresolved_files


def video(name):
    return dict(name=name, path='/fixture/' + name, size=1000, isDirectory=False)


class PeriodGuard(unittest.TestCase):
    def setUp(self):
        self.period = dict(is_segmented=True, mapping={'1': [1, 2], '2': [1, 2]},
                           ordinals={'1': 1, '2': 1, '3': 2, '4': 2})

    def test_mapped_linear_episode_is_not_period_overflow(self):
        self.assertEqual(unresolved_files([video('Show.S01E04.mkv')], 1, 2, self.period), [])

    def test_unknown_ordinal_still_blocks(self):
        self.assertEqual(len(unresolved_files([video('Show.S01E05.mkv')], 1, 2, self.period)), 1)

    def test_explicit_part_outside_period_range_still_blocks(self):
        self.assertEqual(len(unresolved_files([video('Show.S01E04.Part1.mkv')], 1, 2, self.period)), 1)

    def test_stale_or_incomplete_mapping_does_not_release_overflow(self):
        for period in ({}, dict(self.period, is_segmented=False), dict(self.period, mapping={'1': [1, 2]}),
                       dict(self.period, ordinals={'4': 2}), dict(self.period, mapping={'bad': []})):
            with self.subTest(period=period):
                self.assertEqual(len(unresolved_files([video('Show.S01E04.mkv')], 1, 2, period)), 1)

    def test_wrong_season_and_zero_size_still_block(self):
        self.assertEqual(len(unresolved_files([video('Show.S02E04.mkv')], 1, 2, self.period)), 1)
        self.assertEqual(len(unresolved_files([dict(video('Show.S01E04.mkv'), size=0)], 1, 2, self.period)), 1)


class RecheckRouting(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown
    season = f.DatabaseRegression.season

    def test_recalculate_keeps_post_download_review_guards(self):
        rec = self.season(status='identity_review', conflict_json=json.dumps({'kind':'post_download_content','blocking':True}))
        client = SimpleNamespace(close=AsyncMock())
        with patch('app.api.tasks.resolve_active_season_mapping', new=AsyncMock(return_value=None)), \
             patch('app.clients.clouddrive2.CloudDrive2Client', return_value=client), \
             patch('app.clients.moviepilot.MoviePilotClient', return_value=client), \
             patch('app.clients.tmdb.TMDBClient', return_value=client), \
             patch('app.services.post_download_review.review_after_download', new=AsyncMock(return_value={'ok':False,'reason':'文件变化'})) as review, \
             patch('app.core.inspector.run_inspection', new=AsyncMock()) as ordinary:
            self.assertFalse(f.immediate(tasks._apply_in_place_recalculate(self.db, rec, fetch_remote=True)))
            review.assert_awaited_once()
            ordinary.assert_not_awaited()
            self.assertEqual(json.loads(rec.evidence_json)['last_remote_recheck_error'], '文件变化')


class AttachmentAiring(unittest.IsolatedAsyncioTestCase):
    async def test_verified_airing_with_only_attachments_returns_to_airing(self):
        from app.core.inspector import run_inspection
        from test_v2598_variety_anomalies_and_cd2_links import FakeCD2
        show = '/src/tv/Show [tmdbid=1]'
        disk = FakeCD2({show: [dict(name='Season 1', path=show+'/Season 1', size=0, isDirectory=True)],
                        show+'/Season 1': [dict(name='season.nfo', path=show+'/Season 1/season.nfo', size=100, isDirectory=False)],
                        '/dst/tv': []})
        mp = SimpleNamespace(check_mediaserver_exists_remote=AsyncMock(return_value={'checked': True, 'season_episodes': {}}))
        for broadcast, expected in [('airing','airing'), ('unknown','archive_check')]:
            meta = {1: dict(total=17, finished=False, broadcast_evidence=dict(status=broadcast, schedule_verified=broadcast=='airing'))}
            with patch('app.core.inspector._resolve_show_metadata', new=AsyncMock(return_value=(1,meta))):
                result = await run_inspection('test', show, cd2_client=disk, mp_client=mp,
                                              archive_root='/dst', global_source_root='/src')
            self.assertEqual(result.seasons[0].status, expected)
        self.assertEqual(disk.moves+disk.deletes+disk.renames, [])


if __name__ == '__main__':
    unittest.main()
