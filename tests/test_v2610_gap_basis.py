import unittest
from unittest.mock import AsyncMock, patch
from app.core.inspector import _split_tail_basis, diagnose_season, run_inspection
from app.core.episode_parser import parse_episode
from test_v2598_variety_anomalies_and_cd2_links import FakeCD2


def metadata(dated=False):
    titles = {1:'第1期上：开场', 2:'第1期下：继续', 3:'第2期上：重逢', 4:'第2期下：收官', 5:'第 5 集', 6:'第 6 集'}
    return dict(total=6, tmdb_total=6, douban_total=2, douban_id='fixture', finished=True,
                is_split_edition=True, episode_titles=titles, broadcast_evidence=dict(status='finished', schedule_verified=True,
                aired_episodes=list(range(1, 7 if dated else 5)), undated_episodes=[] if dated else [5, 6]))


class GapBasis(unittest.IsolatedAsyncioTestCase):
    async def inspect(self, info, names):
        root = '/src/tv/Show [tmdbid=1]'; season = root + '/Season 1'
        disk = FakeCD2({root:[dict(name='Season 1', path=season, size=0, isDirectory=True)],
                        season:[dict(name=n,path=season+'/'+n,size=1000,isDirectory=False) for n in names], '/dst/tv':[]})
        with patch('app.core.inspector._resolve_show_metadata', new=AsyncMock(return_value=(1,{1:info}))):
            result = await run_inspection('fixture',root,cd2_client=disk,archive_root='/dst',global_source_root='/src')
        return result.seasons[0]

    async def test_undated_tail_is_not_a_download_target(self):
        diag = await self.inspect(metadata(), [f'Show.S01E0{i}.mkv' for i in range(1,5)])
        self.assertEqual((diag.total_episodes, diag.missing_episodes, diag.status),(4, [], 'archive_ready'))

    async def test_real_gap_survives_tail_reduction(self):
        diag = await self.inspect(metadata(), [f'Show.S01E0{i}.mkv' for i in (1,3,4)])
        self.assertEqual((diag.total_episodes, diag.missing_episodes), (4,[2]))

    async def test_dated_generic_tail_and_only_derivative(self):
        diag = await self.inspect(metadata(True), ['Show.S01E01.Pure.mkv'] + [f'Show.S01E0{i}.mkv' for i in (2,3,4)])
        self.assertEqual((diag.status,diag.missing_episodes), ('period_review',[]))
        self.assertIn('E01 已见同号衍生版本',diag.status_detail)
        self.assertIn('E05–E06',diag.status_detail)

    def test_ambiguous_metadata_is_not_collapsed(self):
        for field, value in [('partial_listing',True), ('finished',False), ('episode_titles',{1:'第1期上',2:'第2期下'})]:
            info=metadata(); info[field]=value
            self.assertIsNone(_split_tail_basis(info,6,2))
        info=metadata();info['episode_titles'][5]='第3期上：下一期';self.assertIsNone(_split_tail_basis(info,6,2))

    def test_gap_count_has_episode_numbers(self):
        self.assertIn('12 集（E25–E36）',diagnose_season(list(range(1,25)),36,True,False)[1])
        self.assertEqual(parse_episode('Show.S05E07.加播.mkv','',100).content_kind,'extra_ep')


if __name__ == '__main__':
    unittest.main()
