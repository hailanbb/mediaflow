"""核查回执区分完成取证、仍留异常及沿用终态。"""
import unittest
from unittest.mock import AsyncMock, patch
import test_v2551_review_closure as f
from app.api import tasks


class RecheckReceipts(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown
    season = f.DatabaseRegression.season

    def result(self, success=True):
        with patch.object(tasks, '_apply_in_place_recalculate', new=AsyncMock(return_value=success)):
            return f.immediate(tasks._run_task_reevaluate_impl(self.db, 't', tasks.RecalculateRequest(record_ids=['s'], fetch_remote=True)))

    def test_success_can_still_be_anomaly_with_reason(self):
        self.season(status='unknown', status_detail='作品季号尚未核实', evidence_json='{}', duplicate_episodes_json='[]')
        row = self.result()['record_results'][0]
        self.assertEqual((row['outcome'], row['category']), ('checked', 'anomaly'))
        self.assertEqual(row['detail'], '作品季号尚未核实')

    def test_ready_uses_actual_module_category(self):
        self.season(status='period_ready', evidence_json='{"review_plan_preview":{"can_clean":false}}')
        row = self.result()['record_results'][0]
        self.assertEqual(row['category'], 'archive')
        self.assertEqual(row['category_label'], '齐全可归档')

    def test_failure_preserves_error_in_receipt(self):
        self.season(status='unknown', evidence_json='{"last_remote_recheck_error":"目录读取失败"}')
        row = self.result(False)['record_results'][0]
        self.assertEqual(row['outcome'], 'failed')
        self.assertEqual(row['detail'], '目录读取失败')

    def test_terminal_is_skipped_and_not_claimed_rechecked(self):
        self.season(status='source_absent', evidence_json='{}')
        result = self.result()
        self.assertEqual(result['updated_count'], 0)
        row = result['record_results'][0]
        self.assertEqual((row['outcome'], row['category']), ('skipped', 'closed'))


if __name__ == '__main__':
    unittest.main()
