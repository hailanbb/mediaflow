"""整期与完整分段混合覆盖的离线回归。"""
import sys
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.segments import diagnose_periods_structured


class MixedPeriodCoverage(unittest.TestCase):
    def files(self, parts=(1, 2)):
        names = [
            f'势均力敌的我们 - S01E{n:02d} - Shi.Jun.Li.Di.De.Wo.Men.S01E{n:02d}.2024.2160p.WEB-DL.H265.AAC-HHWEB.mp4'
            for n in range(1, 11) if n != 6
        ]
        names += [
            f'势均力敌的我们 - S01E06-Part{part} - [势均力敌的我们 第一季].Live.and.Love.2024.S01E06.Part{part}.2160p.WEB-DL.HEVC.DDP.2Audios-QHstudIo.mp4'
            for part in parts
        ]
        return [dict(name=name, path='/fixture/' + name, size=1000000, isDirectory=False) for name in names]

    def diagnose(self, files, **kwargs):
        args = dict(files=files, season=1, mapping={n: [1, 2] for n in range(1, 11)},
                    ordinals={n: (n + 1) // 2 for n in range(1, 21)}, total=10,
                    finished=True, archive_present=False, whole_period_verified=True)
        args.update(kwargs)
        return diagnose_periods_structured(**args)

    def test_user_filenames_complete_mixed_season(self):
        result = self.diagnose(self.files())
        self.assertEqual(result['result'][0], 'period_ready')
        self.assertEqual(result['result'][2], [])
        self.assertEqual(result['result'][3], list(range(1, 11)))
        self.assertIn('整期文件与完整分段', result['detail'])

    def test_either_missing_part_cannot_complete_season(self):
        for parts in ((1,), (2,), (1, 1)):
            with self.subTest(parts=parts):
                result = self.diagnose(self.files(parts))
                self.assertNotEqual(result['result'][0], 'period_ready')
                self.assertFalse(result.get('period_complete'))

    def test_three_part_mapping_requires_part_three(self):
        mapping = {n: [1, 2] for n in range(1, 11)}
        mapping[6] = [1, 2, 3]
        self.assertNotEqual(self.diagnose(self.files(), mapping=mapping)['result'][0], 'period_ready')
        self.assertEqual(self.diagnose(self.files((1, 2, 3)), mapping=mapping)['result'][0], 'period_ready')

    def test_zero_size_or_wrong_season_cannot_complete(self):
        files = self.files()
        files[-1]['size'] = 0
        self.assertFalse(self.diagnose(files).get('period_complete'))
        files = self.files()
        files[-1]['name'] = files[-1]['name'].replace('S01', 'S02')
        self.assertFalse(self.diagnose(files).get('period_complete'))

    def test_unverified_whole_periods_remain_for_review(self):
        self.assertEqual(self.diagnose(self.files(), whole_period_verified=False)['result'][0], 'period_review')

    def test_douban_count_can_confirm_existing_whole_period_interpretation(self):
        self.assertEqual(self.diagnose(self.files(), whole_period_verified=False, douban_total=10)['result'][0], 'period_ready')

    def test_archive_present_keeps_cross_library_review(self):
        result = self.diagnose(self.files(), archive_present=True)
        self.assertTrue(result['period_complete'])
        self.assertEqual(result['result'][0], 'period_review')

    def test_airing_season_stays_airing(self):
        self.assertEqual(self.diagnose(self.files(), finished=False)['result'][0], 'airing')


class InspectionMixedCoverage(unittest.IsolatedAsyncioTestCase):
    async def test_normal_inspection_entry_accepts_mixed_periods(self):
        from app.core.inspector import run_inspection
        from test_v2598_variety_anomalies_and_cd2_links import FakeCD2
        show_name = '势均力敌的我们 (2024) [tmdbid=254532]'
        show = '/src/综艺/' + show_name
        season = show + '/Season 1'
        files = MixedPeriodCoverage().files()
        files = [dict(item, path=season + '/' + item['name']) for item in files]
        disk = FakeCD2({
            '/src/综艺': [dict(name=show_name, path=show, isDirectory=True, size=0)],
            show: [dict(name='Season 1', path=season, isDirectory=True, size=0)],
            season: files,
            '/dst/综艺': [],
        })
        meta = {1: dict(total=20, douban_total=10, douban_id='36894157', finished=True,
                        parts={n: [1, 2] for n in range(1, 11)},
                        ordinals={n: (n + 1) // 2 for n in range(1, 21)},
                        broadcast_evidence=dict(status='finished', schedule_verified=True))}
        with patch('app.core.inspector._resolve_show_metadata', new=AsyncMock(return_value=(254532, meta))):
            result = await run_inspection('fixture', '/src/综艺', cd2_client=disk,
                                          archive_root='/dst', global_source_root='/src')
        self.assertEqual(len(result.seasons), 1)
        self.assertEqual(result.seasons[0].status, 'period_ready')
        self.assertEqual(result.seasons[0].missing_episodes, [])
        self.assertEqual(result.seasons[0].recognized_episodes, list(range(1, 11)))
        self.assertEqual(disk.moves + disk.deletes + disk.renames, [])


if __name__ == '__main__':
    unittest.main()
