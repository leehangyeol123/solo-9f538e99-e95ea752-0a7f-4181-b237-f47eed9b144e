"""DFS 演练引擎自测（纯标准库 unittest：python -m unittest -v）。"""

import sys
import os
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from engine import (  # noqa: E402
    CAC_REQUIRED_BEATS,
    RADAR_BLOCK_BEATS,
    TOTAL_BEATS,
    ValidationError,
    build_config,
    default_config,
    plan,
)


def make_payload(**overrides):
    p = default_config()
    p.update(overrides)
    return p


def cfg(**overrides):
    return build_config(make_payload(**overrides))


class TestBaseline(unittest.TestCase):
    def test_default_scenario_is_feasible_and_meets_hard_constraints(self):
        r = plan(cfg())
        self.assertTrue(r.feasible, r.reasons)
        self.assertEqual(len(r.steps), TOTAL_BEATS)
        # 末拍必须发完当拍全部包
        last = r.steps[-1]
        self.assertEqual(last.sent, last.demand)
        self.assertEqual(last.lost, 0)
        # 连续停发不超限
        self.assertLessEqual(r.longest_idle, 2)
        # 统计与逐拍数据一致
        self.assertEqual(r.delivered, sum(s.sent for s in r.steps))
        self.assertEqual(r.total_lost, sum(s.lost for s in r.steps))
        self.assertEqual(r.delivered + r.total_lost, r.total_demand)
        self.assertEqual(r.switch_count, sum(1 for s in r.steps if s.switching))

    def test_radar_forces_switch_beat_with_no_packets(self):
        # 起始 DFS 信道第 6 拍遇雷达
        r = plan(cfg(radar_beats={"0": [6], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        hit = r.steps[5]
        self.assertEqual(hit.radar_hit, 0)
        self.assertTrue(hit.switching)
        self.assertEqual(hit.sent, 0)
        self.assertEqual(hit.lost, 50)  # 当拍没发出的包按丢失计
        # 禁用 4 拍：第 6,7,8,9 拍
        for b in (6, 7, 8, 9):
            self.assertIn(0, r.steps[b - 1].blocked_channels)
        self.assertNotIn(0, r.steps[9].blocked_channels)  # 第 10 拍恢复可检测
        # 雷达后 CAC 作废：第 6 拍该信道进度归零
        self.assertEqual(hit.cac_progress[0], 0)
        self.assertNotIn(0, hit.cac_passed)

    def test_block_window_is_exactly_four_beats(self):
        r = plan(cfg(radar_beats={"0": [20], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        for b in range(20, 20 + RADAR_BLOCK_BEATS):
            self.assertIn(0, r.steps[b - 1].blocked_channels)
        self.assertNotIn(0, r.steps[23].blocked_channels)  # 第 24 拍窗口结束


class TestCAC(unittest.TestCase):
    def test_second_dfs_needs_three_consecutive_cac_before_use(self):
        # 起始信道 0；信道 1 从未通过，任何切换到它的动作前必须有连续 3 拍监听
        r = plan(cfg(radar_beats={"0": [], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        first_use = next((s.beat for s in r.steps if s.channel == 1 and not s.switching), None)
        if first_use is not None:
            # 找到切入 1 的换频拍
            sw = next(s for s in r.steps if s.channel == 1 and s.switching)
            self.assertIn(1, sw.cac_passed)
            # 切入前一拍监听进度应已达 3
            prev = r.steps[sw.beat - 2]
            self.assertEqual(prev.cac_progress[1], CAC_REQUIRED_BEATS)

    def test_interrupted_cac_resets_to_zero(self):
        """检测被打断：监听不连续时进度归零，凑不满 3 拍不得启用。"""
        # 信道 0 在第 4 拍遇雷达 => 被迫切走；随后对 0 重新做 CAC，
        # 若中途换监听目标，进度必须归零。
        r = plan(cfg(radar_beats={"0": [4], "1": [12]}, max_consecutive_idle=2))
        self.assertTrue(r.feasible, r.reasons)
        for s in r.steps:
            # 任何拍启用的 DFS 信道必须在已通过集合内
            if not s.switching:
                ch = s.channel
                if ch in (0, 1):
                    self.assertIn(ch, s.cac_passed, f"第 {s.beat} 拍启用了未通过 CAC 的 DFS 信道")
        # 逐拍检查 CAC 进度跳变：增量只能是 +1 或归零或保持 3
        for i in range(1, len(r.steps)):
            prev, cur = r.steps[i - 1], r.steps[i]
            for dfs in (0, 1):
                p, n = prev.cac_progress[dfs], cur.cac_progress[dfs]
                if dfs in cur.cac_passed:
                    self.assertEqual(n, 3)
                else:
                    self.assertTrue(n == 0 or n == p + 1,
                                    f"第 {cur.beat} 拍信道 {dfs} CAC 进度非法跳变 {p}->{n}")

    def test_radar_invalidates_passed_cac(self):
        # 先让信道 1 通过 CAC，再让它遇雷达，结果必须作废
        r = plan(cfg(radar_beats={"0": [2], "1": [10]}, max_consecutive_idle=3))
        self.assertTrue(r.feasible, r.reasons)
        hit = r.steps[9]
        self.assertEqual(hit.radar_hit, 1)
        self.assertNotIn(1, hit.cac_passed)
        self.assertEqual(hit.cac_progress[1], 0)

    def test_monitoring_interruption_resets_partial_cac(self):
        """显式构造检测被打断：起始信道首拍遇雷达切备用，监听射频对信道 1 做
        CAC；第 4 拍信道 1 遇雷达，刚累计的进度/通过结果必须作废归零，之后重查。"""
        r = plan(cfg(radar_beats={"0": [1], "1": [4]}, max_consecutive_idle=3))
        self.assertTrue(r.feasible, r.reasons)
        # 第 1~3 拍对信道 1 累计：1/3 -> 2/3 -> 3/3（通过）
        self.assertEqual(r.steps[0].cac_progress[1], 1)
        self.assertEqual(r.steps[1].cac_progress[1], 2)
        self.assertEqual(r.steps[2].cac_progress[1], CAC_REQUIRED_BEATS)
        self.assertIn(1, r.steps[2].cac_passed)
        # 第 4 拍信道 1 遇雷达：进度与已通过结果一并作废
        self.assertEqual(r.steps[3].radar_hit, 1)
        self.assertEqual(r.steps[3].cac_progress[1], 0)
        self.assertNotIn(1, r.steps[3].cac_passed)
        # 作废后若再次启用信道 1，必须重新连续做满 3 拍；全程不得出现
        # “未通过却在该 DFS 上发包/切入”的情况
        for s in r.steps:
            if s.channel in (0, 1) and s.channel not in s.cac_passed:
                self.fail(f"第 {s.beat} 拍启用了未通过 CAC 的 DFS 信道 {s.channel}")
        # 信道 0 同样被首拍雷达作废，后续重新做满 3 拍才在第 8 拍切回
        self.assertEqual(r.steps[6].cac_progress[0], CAC_REQUIRED_BEATS)
        self.assertIn(0, r.steps[7].cac_passed)

    def test_non_dfs_backup_needs_no_cac(self):
        # 起始信道首拍即遇雷达，必须立刻切到备用（DFS 信道 1 无 CAC 不可能切）
        r = plan(cfg(radar_beats={"0": [1], "1": []}, max_consecutive_idle=2))
        self.assertTrue(r.feasible, r.reasons)
        self.assertTrue(r.steps[0].switching)
        self.assertEqual(r.steps[0].channel, 2)
        # 备用信道无需 CAC，第 2 拍即可驻留发包
        self.assertFalse(r.steps[1].switching)
        self.assertEqual(r.steps[1].channel, 2)
        self.assertEqual(r.steps[1].sent, 25)
        # 之后任何 DFS 信道启用前，都必须先连续做满 3 拍 CAC
        dfs_tx = [s for s in r.steps if not s.switching and s.channel in (0, 1)]
        self.assertTrue(dfs_tx)
        for s in dfs_tx:
            self.assertIn(s.channel, s.cac_passed)
        # 首次回到 DFS 的换频拍，目标信道当时已通过
        first_dfs_switch = next(s for s in r.steps
                                if s.switching and s.channel in (0, 1))
        self.assertIn(first_dfs_switch.channel, first_dfs_switch.cac_passed)


class TestSwitchingAndLoss(unittest.TestCase):
    def test_switch_beat_sends_nothing_and_counts_loss(self):
        r = plan(cfg(radar_beats={"0": [8], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        for s in r.steps:
            if s.switching:
                self.assertEqual(s.sent, 0)
                self.assertEqual(s.lost, s.demand)
                self.assertGreaterEqual(s.stop_streak, 1)

    def test_channel_cap_creates_loss_on_stay_beats(self):
        # 备用信道上限 25 < 需求 50：驻留备用的拍只发 25，丢 25
        r = plan(cfg(radar_beats={"0": [3], "1": [10]}, max_consecutive_idle=3))
        self.assertTrue(r.feasible, r.reasons)
        for s in r.steps:
            if not s.switching and s.channel == 2:
                self.assertEqual(s.sent, 25)
                self.assertEqual(s.lost, 25)

    def test_last_beat_must_deliver_full_demand(self):
        # 备用 cap 不足全发 => 末拍不能停在备用；若两条 DFS 末拍都被禁用则无解
        r = plan(cfg(radar_beats={"0": [22], "1": [22]}, max_consecutive_idle=3))
        # 第 22 拍两 DFS 同时遇雷达，禁用 22-25；末拍 24 两 DFS 均禁用，
        # 备用 cap=25 < 50 => 末拍发不完 => 无解
        self.assertFalse(r.feasible)
        self.assertTrue(any("末拍" in x or "备用" in x for x in r.reasons))


class TestInfeasible(unittest.TestCase):
    def test_zero_idle_tolerance_with_radar_is_infeasible(self):
        r = plan(cfg(radar_beats={"0": [5], "1": []}, max_consecutive_idle=0))
        self.assertFalse(r.feasible)
        self.assertTrue(r.reasons)

    def test_diagnosis_when_no_recovery_window_for_cac(self):
        # 信道 1 在第 22 拍才遇雷达，窗口到 25，之后只剩 24 拍，做不满 3 拍 CAC
        r = plan(cfg(radar_beats={"0": [2], "1": [22]}, max_consecutive_idle=3))
        # 该场景仍可能可行（一直用备用/信道0），但若不可行，原因应可解释
        if not r.feasible:
            self.assertTrue(any("CAC" in x for x in r.reasons))

    def test_both_dfs_radar_same_beat_uses_backup(self):
        r = plan(cfg(radar_beats={"0": [10], "1": [10]}, max_consecutive_idle=3))
        self.assertTrue(r.feasible, r.reasons)
        beat10 = r.steps[9]
        self.assertEqual(beat10.channel, 2)  # 当拍只能切备用
        self.assertTrue(beat10.switching)


class TestValidation(unittest.TestCase):
    def test_bad_inputs_rejected(self):
        with self.assertRaises(ValidationError) as cm:
            build_config({
                "packets_per_beat": -3,
                "max_consecutive_idle": -1,
                "start_channel": 2,
                "channels": [
                    {"name": "a", "is_dfs": True, "cap": 60},
                    {"name": "b", "is_dfs": True, "cap": 60},
                    {"name": "c", "is_dfs": False, "cap": 25},
                ],
                "radar_beats": {"0": [99], "1": []},
            })
        msg = " ".join(cm.exception.messages)
        self.assertIn("每拍扫码包数", msg)
        self.assertIn("连续停发", msg)
        self.assertIn("起始信道", msg)
        self.assertIn("99", msg)

    def test_channel_layout_must_be_two_dfs_plus_backup(self):
        with self.assertRaises(ValidationError):
            build_config(make_payload(channels=[
                {"name": "a", "is_dfs": False, "cap": 60},
                {"name": "b", "is_dfs": True, "cap": 60},
                {"name": "c", "is_dfs": True, "cap": 25},
            ]))

    def test_radar_beats_dedup_and_sort(self):
        c = build_config(make_payload(radar_beats={"0": [9, 3, 3, 15], "1": []}))
        self.assertEqual(c.radar_beats[0], (3, 9, 15))


class TestOptimality(unittest.TestCase):
    def test_delivered_maximized_and_switch_minimized(self):
        # 无雷达时最优解 = 全程驻留已通过的起始 DFS：零丢失、零换频
        r = plan(cfg(radar_beats={"0": [], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        self.assertEqual(r.delivered, r.total_demand)
        self.assertEqual(r.total_lost, 0)
        self.assertEqual(r.switch_count, 0)
        self.assertEqual(r.longest_idle, 0)

    def test_monitor_runs_in_parallel_during_normal_tx(self):
        # 无雷达、全程驻留时，监听射频仍可并行对空闲 DFS 做 CAC
        r = plan(cfg(radar_beats={"0": [], "1": []}))
        self.assertTrue(r.feasible, r.reasons)
        monitored = [s for s in r.steps if s.monitor == 1]
        self.assertGreaterEqual(len(monitored), 3)
        # 连续 3 拍后信道 1 通过
        self.assertIn(1, r.steps[2].cac_passed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
