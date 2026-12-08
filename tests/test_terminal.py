"""终端跟频演练自测（纯标准库 unittest：python -m unittest tests.test_terminal -v）。

覆盖：
- CSA 通告生成条件（主动换频 + 前一拍驻留可发信标；雷达迫使不预告；连续换频无 CSA）
- 终端按时跟频 / 通告漏听 / 不在同频
- 跟频拍计入漏收但触发计数自下一拍重计
- 阈值触发扫频、两种轮询序列、听到信标停止并驻留
- 末拍未恢复标记与汇总一致性
- 参数校验
- 独立规则校验器 + 随机差分（消费 terminal_to_dict 输出核对）
"""

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from engine import TOTAL_BEATS, ValidationError, build_config, default_config, plan, result_to_dict  # noqa: E402
from terminal import (  # noqa: E402
    SCAN_MODE_PER_BEAT,
    SCAN_MODE_PER_TWO,
    build_terminal_params,
    default_terminal_config,
    extract_csa_events,
    scan_channel_at,
    simulate_terminal,
    terminal_to_dict,
)


def cap_switch_payload(**overrides):
    """起始 DFS 上限压低到 25：最优安排会在第 4 拍主动切到信道②，
    第 3 拍（CAC 刚完成的驻留拍）发出 CSA（目标 1、切换拍 4）。"""
    p = default_config()
    p["channels"] = [
        {"name": "DFS-5250 (ch52)", "is_dfs": True, "cap": 25},
        {"name": "DFS-5570 (ch116)", "is_dfs": True, "cap": 60},
        {"name": "备用-2412 (ch1)", "is_dfs": False, "cap": 25},
    ]
    p["radar_beats"] = {"0": [], "1": []}
    p.update(overrides)
    return p


def run_term(payload, terminal=None):
    cfg = build_config(payload)
    ap = plan(cfg)
    assert ap.feasible, ap.reasons
    if terminal is None:
        params = build_terminal_params({})
    else:
        params = build_terminal_params({"terminal": terminal})
    term = simulate_terminal(cfg, ap, params)
    return cfg, ap, term, terminal_to_dict(term)


class TestCsaExtraction(unittest.TestCase):
    def test_active_switch_preceded_by_tx_gets_csa(self):
        cfg, ap, _, d = run_term(cap_switch_payload())
        events = d["csa_events"]
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual((e["announce_beat"], e["switch_beat"],
                          e["channel"], e["target"]), (3, 4, 0, 1))
        # AP 安排本身：第 3 拍驻留信道 0，第 4 拍换频到信道 1
        self.assertFalse(ap.steps[2].switching)
        self.assertEqual(ap.steps[2].channel, 0)
        self.assertTrue(ap.steps[3].switching)
        self.assertEqual(ap.steps[3].channel, 1)

    def test_radar_forced_switches_have_no_csa(self):
        # 默认场景两次换频（第 6、14 拍）均为雷达迫使
        cfg = build_config(default_config())
        ap = plan(cfg)
        events = extract_csa_events(cfg, ap)
        self.assertEqual(events, [])
        d = terminal_to_dict(simulate_terminal(
            cfg, ap, build_terminal_params({})))
        self.assertEqual(d["summary"]["csa_sent"], 0)

    def test_consecutive_switch_beat_has_no_csa(self):
        # 构造“第 2、3 拍连续换频”的安排：第 2 拍的换频前一拍（第 1 拍）
        # 驻留 => 生成 CSA；第 3 拍的换频前一拍（第 2 拍）本身静默 => 无 CSA。
        class FakeStep:
            def __init__(self, beat, switching, channel):
                self.beat = beat
                self.switching = switching
                self.channel = channel

        spec = [("TX", 0)] * TOTAL_BEATS
        spec[1] = ("SWITCH", 2)   # 第 2 拍 0 -> 2
        spec[2] = ("SWITCH", 1)   # 第 3 拍 2 -> 1（前一拍在换频）

        class FakeResult:
            feasible = True
            steps = [FakeStep(b + 1, act == "SWITCH", ch)
                     for b, (act, ch) in enumerate(spec)]

        cfg = build_config(default_config())
        ev = extract_csa_events(cfg, FakeResult())
        self.assertEqual([(e.announce_beat, e.switch_beat, e.channel, e.target)
                          for e in ev], [(1, 2, 0, 2)])


class TestScanSequence(unittest.TestCase):
    def test_per_beat_sequence(self):
        self.assertEqual(
            [scan_channel_at(SCAN_MODE_PER_BEAT, k) for k in range(7)],
            [0, 1, 2, 0, 1, 2, 0],
        )

    def test_per_two_sequence(self):
        self.assertEqual(
            [scan_channel_at(SCAN_MODE_PER_TWO, k) for k in range(8)],
            [0, 0, 1, 1, 2, 2, 0, 0],
        )


class TestCsaFollowing(unittest.TestCase):
    def test_heard_csa_follows_on_time_and_recovers_next_beat(self):
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [], "scan_threshold": 3,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        rows = {r["beat"]: r for r in d["rows"]}
        self.assertEqual(rows[3]["csa_status"], "received")
        self.assertTrue(rows[3]["csa_received"])
        # 第 4 拍：按时跟频到信道②，跟频拍 AP 静默 => 未听到
        self.assertTrue(rows[4]["follow_beat"])
        self.assertEqual(rows[4]["terminal_channel"], 1)
        self.assertFalse(rows[4]["beacon_heard"])
        # 跟频拍不累计进触发计数
        self.assertEqual(rows[4]["trigger_streak"], 0)
        # 第 5 拍在信道②恢复
        self.assertTrue(rows[5]["beacon_heard"])
        self.assertTrue(rows[5]["recovered"])
        self.assertEqual(rows[5]["recovery_via"], "csa")
        s = d["summary"]
        self.assertEqual(s["recovery_beats"], [5])
        self.assertEqual(s["follow_count"], 1)
        self.assertEqual((s["csa_sent"], s["csa_received"], s["csa_missed"]), (1, 1, 0))
        self.assertEqual(s["longest_miss"], 1)
        self.assertTrue(s["recovered_at_end"])
        self.assertEqual(s["end_terminal_channel"], 1)
        self.assertEqual(s["scan_episode_count"], 0)

    def test_follow_beat_clause_prevents_spurious_scan_at_threshold_one(self):
        # 阈值=1：若把跟频拍的静默计入触发，第 4 拍末就会错误启动扫频；
        # 规则要求触发计数自下一拍重计 => 全程无扫频，第 5 拍正常恢复。
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [], "scan_threshold": 1,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        s = d["summary"]
        self.assertEqual(s["scan_episode_count"], 0)
        self.assertEqual(s["follow_count"], 1)
        self.assertEqual(s["recovery_beats"], [5])
        self.assertTrue(all(r["terminal_mode"] == "listen" for r in d["rows"]))


class TestAnnouncementMissAndScan(unittest.TestCase):
    def test_missed_csa_then_threshold_scan_recovers(self):
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [3], "scan_threshold": 2,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        rows = {r["beat"]: r for r in d["rows"]}
        # 第 3 拍 CSA 发出但模拟漏听
        self.assertEqual(rows[3]["csa_status"], "missed_sim")
        self.assertFalse(rows[3]["csa_received"])
        # 第 4 拍 AP 换频（终端不知情、未跟频），漏收触发计数到 2
        self.assertEqual(rows[4]["terminal_channel"], 0)
        self.assertEqual(rows[4]["trigger_streak"], 2)
        self.assertTrue(rows[4]["scan_started_next"])
        # 第 5 拍首扫信道①（槽 0，仍是旧信道，AP 在②）
        self.assertEqual(rows[5]["terminal_mode"], "scan")
        self.assertEqual(rows[5]["scan_slot"], 0)
        self.assertEqual(rows[5]["terminal_channel"], 0)
        self.assertFalse(rows[5]["beacon_heard"])
        # 第 6 拍轮转到信道②，听到信标恢复
        self.assertEqual(rows[6]["scan_slot"], 1)
        self.assertEqual(rows[6]["terminal_channel"], 1)
        self.assertTrue(rows[6]["beacon_heard"])
        self.assertTrue(rows[6]["recovered"])
        self.assertEqual(rows[6]["recovery_via"], "scan")
        s = d["summary"]
        self.assertEqual(s["recovery_beats"], [6])
        self.assertEqual(s["longest_miss"], 3)  # 第 3、4、5 拍
        self.assertEqual(s["csa_sent"], 1)
        self.assertEqual(s["csa_received"], 0)
        self.assertEqual(s["csa_missed"], 1)
        self.assertEqual(s["follow_count"], 0)
        self.assertTrue(s["recovered_at_end"])
        self.assertEqual(s["scan_episode_count"], 1)
        ep = s["scan_episodes"][0]
        self.assertEqual((ep["start_beat"], ep["end_beat"], ep["channels"]),
                         (5, 6, [0, 1]))
        self.assertTrue(ep["recovered"])

    def test_wrong_channel_csa_not_received(self):
        # 终端因更早的漏收已在扫频/异信道时，CSA 即使发出也收不到
        # 构造：漏听第 1、2 拍？第 1/2 拍 AP 在信道 0 发信标，模拟漏听；
        # 阈值 1 => 第 2 拍起扫频：b2 扫 ch0（模拟漏听！miss 含 2），
        # 让 miss=[1,2]，N=1，per_beat：b1 miss trig1 -> b2 扫 ch0 且模拟漏听；
        # b2 末推进 ch1 -> b3 扫 ch1；而 b3 AP 在 ch0 发 CSA（目标1），
        # 终端在 ch1 => wrong_channel。
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [1, 2], "scan_threshold": 1,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        rows = {r["beat"]: r for r in d["rows"]}
        self.assertEqual(rows[3]["csa_status"], "wrong_channel")
        self.assertFalse(rows[3]["csa_received"])


class TestRadarScenario(unittest.TestCase):
    def test_default_radar_two_episodes(self):
        _, _, _, d = run_term(default_config(),
                              {"miss_beats": [], "scan_threshold": 3,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        s = d["summary"]
        self.assertEqual(s["csa_sent"], 0)           # 雷达换频不预告
        self.assertEqual(s["recovery_beats"], [10, 17])
        self.assertEqual(s["longest_miss"], 4)       # 第 6..9 拍
        self.assertEqual(s["scan_episode_count"], 2)
        eps = [(e["start_beat"], e["end_beat"], e["channels"])
               for e in s["scan_episodes"]]
        self.assertEqual(eps, [(9, 10, [0, 1]), (17, 17, [0])])
        rows = {r["beat"]: r for r in d["rows"]}
        self.assertEqual(rows[6]["ap_channel_text"], "①→②")
        self.assertEqual(rows[14]["ap_channel_text"], "②→①")
        self.assertEqual(rows[10]["terminal_channel"], 1)
        self.assertEqual(rows[17]["terminal_channel"], 0)
        self.assertTrue(s["recovered_at_end"])
        self.assertEqual(s["end_terminal_channel"], 0)
        # 全程没有任何 CSA 接收
        self.assertTrue(all(r["csa_status"] == "none" for r in d["rows"]))


class TestEndNotRecovered(unittest.TestCase):
    def test_per_two_high_threshold_leaves_end_unrecovered(self):
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [3], "scan_threshold": 20,
                               "scan_mode": SCAN_MODE_PER_TWO})
        s = d["summary"]
        self.assertFalse(s["recovered_at_end"])
        self.assertTrue(s["unrecovered_at_end"])
        self.assertEqual(s["longest_miss"], 22)
        last = d["rows"][-1]
        self.assertEqual(last["beat"], 24)
        self.assertFalse(last["beacon_heard"])
        self.assertEqual(last["terminal_channel"], 0)   # 每条两拍：b23/b24 都听①
        self.assertEqual(last["terminal_mode"], "scan")
        self.assertEqual(last["scan_slot"], 1)
        ep = s["scan_episodes"][0]
        self.assertEqual((ep["start_beat"], ep["end_beat"], ep["channels"]),
                         (23, None, [0, 0]))
        self.assertFalse(ep["recovered"])

    def test_per_beat_same_params_recovers_on_last_beat(self):
        _, _, _, d = run_term(cap_switch_payload(),
                              {"miss_beats": [3], "scan_threshold": 20,
                               "scan_mode": SCAN_MODE_PER_BEAT})
        s = d["summary"]
        self.assertTrue(s["recovered_at_end"])
        self.assertEqual(s["recovery_beats"], [24])
        ep = s["scan_episodes"][0]
        self.assertEqual((ep["start_beat"], ep["end_beat"], ep["channels"]),
                         (23, 24, [0, 1]))


class TestValidation(unittest.TestCase):
    def test_default_params(self):
        p = build_terminal_params({})
        self.assertEqual(p.miss_beats, ())
        self.assertEqual(p.scan_threshold, 3)
        self.assertEqual(p.scan_mode, SCAN_MODE_PER_BEAT)
        self.assertEqual(default_terminal_config()["scan_mode"], SCAN_MODE_PER_BEAT)

    def test_bad_threshold(self):
        for bad in (0, -1, 25, "x"):
            with self.assertRaises(ValidationError):
                build_terminal_params({"terminal": {"scan_threshold": bad}})

    def test_bad_miss_beat(self):
        with self.assertRaises(ValidationError):
            build_terminal_params({"terminal": {"miss_beats": [0]}})
        with self.assertRaises(ValidationError):
            build_terminal_params({"terminal": {"miss_beats": [25]}})

    def test_bad_mode(self):
        with self.assertRaises(ValidationError):
            build_terminal_params({"terminal": {"scan_mode": "random"}})

    def test_miss_beats_dedup_sort_and_text(self):
        p = build_terminal_params({"terminal": {"miss_beats": [9, 3, 3, 15]}})
        self.assertEqual(p.miss_beats, (3, 9, 15))
        p2 = build_terminal_params({"terminal": {"miss_beats": "3, 7，12"}})
        self.assertEqual(p2.miss_beats, (3, 7, 12))

    def test_terminal_must_be_object(self):
        with self.assertRaises(ValidationError):
            build_terminal_params({"terminal": [1, 2]})


class TestSummaryConsistency(unittest.TestCase):
    def test_rows_and_summary_agree(self):
        for term in [
            {"miss_beats": [3], "scan_threshold": 2, "scan_mode": "per_beat"},
            {"miss_beats": [], "scan_threshold": 3, "scan_mode": "per_beat"},
            {"miss_beats": [1, 10, 20], "scan_threshold": 4, "scan_mode": "per_two"},
        ]:
            _, _, _, d = run_term(cap_switch_payload() if term["miss_beats"] != []
                                  or term["scan_threshold"] != 3
                                  else default_config(), term)
            rows = d["rows"]
            s = d["summary"]
            self.assertEqual(len(rows), TOTAL_BEATS)
            self.assertEqual(s["longest_miss"], max(r["miss_streak"] for r in rows))
            self.assertEqual(s["miss_beat_count"],
                             sum(1 for r in rows if not r["beacon_heard"]))
            self.assertEqual(s["heard_beat_count"],
                             sum(1 for r in rows if r["beacon_heard"]))
            self.assertEqual(s["recovery_beats"],
                             [r["beat"] for r in rows if r["recovered"]])
            self.assertEqual(s["csa_sent"], len(d["csa_events"]))
            self.assertEqual(s["csa_received"],
                             sum(1 for r in rows if r["csa_received"]))
            self.assertEqual(s["follow_count"],
                             sum(1 for r in rows if r["follow_beat"]))
            self.assertEqual(s["recovered_at_end"], rows[-1]["beacon_heard"])
            # 拍号连续
            self.assertEqual([r["beat"] for r in rows], list(range(1, TOTAL_BEATS + 1)))


# --------------------------------------------------------------------------- #
# 独立规则校验器：只消费 /api 风格 dict 输出，不调用 simulate 内部
# --------------------------------------------------------------------------- #
def independent_terminal_check(payload: dict, term_out: dict, ap_out: dict) -> list[str]:
    """按需求文字独立核对终端输出，返回违规列表（空=通过）。"""
    v: list[str] = []
    tp = term_out["params"]
    miss_set = set(tp["miss_beats"])
    n = tp["scan_threshold"]
    mode = tp["scan_mode"]
    rows = term_out["rows"]
    ap_steps = {s["beat"]: s for s in ap_out["steps"]}

    if len(rows) != TOTAL_BEATS:
        v.append(f"终端行数 {len(rows)} != {TOTAL_BEATS}")

    # 独立重建 AP CSA 事实
    cfg = build_config(payload)
    radar_map = {}
    for idx, beats in enumerate(cfg.radar_beats):
        for b in beats:
            radar_map.setdefault(b, set()).add(idx)
    expect_csa = {}
    for s in ap_out["steps"]:
        if not s["switching"] or s["beat"] < 2:
            continue
        prev = ap_out["steps"][s["beat"] - 2]
        if prev["switching"]:
            continue
        if prev["channel"] in radar_map.get(s["beat"], set()):
            continue
        expect_csa[s["beat"] - 1] = (prev["channel"], s["channel"], s["beat"])

    tch = cfg.start_channel
    cur_mode = "listen"
    slot = 0
    miss_run = trig = 0
    follow_plan = {}
    recovery_beats = []
    scan_eps = []
    cur_ep = None
    for r in rows:
        b = r["beat"]
        aps = ap_steps[b]
        beat_mode = cur_mode  # 本拍开始时的模式（拍末才转移）
        # 拍首跟频
        is_follow = b in follow_plan
        if is_follow:
            tch = follow_plan.pop(b)
        if r["terminal_channel"] != tch:
            v.append(f"第 {b} 拍终端信道 {r['terminal_channel']} != 独立状态 {tch}")
        if r["follow_beat"] != is_follow:
            v.append(f"第 {b} 拍 follow_beat 标记不一致")
        if r["terminal_mode"] != beat_mode:
            v.append(f"第 {b} 拍 terminal_mode {r['terminal_mode']} != 独立 {beat_mode}")
        if beat_mode == "listen" and r["scan_slot"] is not None:
            v.append(f"第 {b} 拍守候模式却带 scan_slot={r['scan_slot']}")

        # AP 事实与 AP 安排一致
        if aps["switching"]:
            if r["ap_channel"] is not None:
                v.append(f"第 {b} 拍 AP 换频静默但 ap_channel={r['ap_channel']}")
        else:
            if r["ap_channel"] != aps["channel"]:
                v.append(f"第 {b} 拍 AP 信道 {r['ap_channel']} != 安排 {aps['channel']}")

        # CSA 事实
        if b in expect_csa:
            ch, tgt, sb = expect_csa[b]
            if not r["csa"] or r["csa"]["target"] != tgt or r["csa"]["switch_beat"] != sb:
                v.append(f"第 {b} 拍应存在 CSA -> {tgt}@ {sb}，输出缺失/错误")
            # 接收判定
            if b in miss_set:
                want_status = "missed_sim"
            elif ch == tch:
                want_status = "received"
                follow_plan[sb] = tgt
            else:
                want_status = "wrong_channel"
            if r["csa_status"] != want_status:
                v.append(f"第 {b} 拍 CSA 状态 {r['csa_status']} != 独立 {want_status}")
        else:
            if r["csa_status"] != "none":
                v.append(f"第 {b} 拍不应有 CSA，状态={r['csa_status']}")

        # 信标听到判定
        ap_beacon_ch = None if aps["switching"] else aps["channel"]
        want_hear = ap_beacon_ch is not None and ap_beacon_ch == tch and b not in miss_set
        if r["beacon_heard"] != want_hear:
            v.append(f"第 {b} 拍 beacon_heard {r['beacon_heard']} != 独立 {want_hear}")
        if r["simulated_miss"] != (b in miss_set):
            v.append(f"第 {b} 拍 simulated_miss 标记错误")

        # 计数
        if want_hear:
            miss_run = 0
            trig = 0
            if r["recovered"]:
                recovery_beats.append(b)
                if cur_mode == "scan":
                    if cur_ep is None:
                        v.append(f"第 {b} 拍标记扫频恢复但无进行中的扫频轮次")
                    else:
                        cur_ep["end"] = b
                        cur_ep["rec"] = True
                        cur_ep = None
                cur_mode = "listen"
                slot = 0
        else:
            miss_run += 1
            if is_follow:
                trig = 0
            else:
                trig += 1
            if r["miss_streak"] != miss_run:
                v.append(f"第 {b} 拍 miss_streak {r['miss_streak']} != {miss_run}")
            if r["trigger_streak"] != trig:
                v.append(f"第 {b} 拍 trigger_streak {r['trigger_streak']} != {trig}")

            if cur_mode == "scan":
                # 扫频序列核对
                want_ch = scan_channel_at(mode, slot)
                if tch != want_ch:
                    v.append(f"第 {b} 拍扫频信道 {tch} 不符合序列槽 {slot}（应为 {want_ch}）")
                if r["scan_slot"] != slot:
                    v.append(f"第 {b} 拍 scan_slot {r['scan_slot']} != {slot}")
                if cur_ep is not None:
                    cur_ep["chs"].append(tch)
                slot += 1
                tch = scan_channel_at(mode, slot)
            elif trig >= n and b < TOTAL_BEATS:
                # 下一拍进入扫频
                if not r["scan_started_next"]:
                    v.append(f"第 {b} 拍达到阈值但未标记 scan_started_next")
                cur_mode = "scan"
                slot = 0
                tch = scan_channel_at(mode, 0)
                cur_ep = {"start": b + 1, "end": None, "chs": [], "rec": False}
                scan_eps.append(cur_ep)
        if want_hear and r["miss_streak"] != 0:
            v.append(f"第 {b} 拍听到信标但 miss_streak 非 0")

    # 汇总核对
    sm = term_out["summary"]
    if sm["recovery_beats"] != recovery_beats:
        v.append(f"恢复拍次汇总 {sm['recovery_beats']} != 独立 {recovery_beats}")
    if sm["longest_miss"] != max((r["miss_streak"] for r in rows), default=0):
        v.append("longest_miss 汇总不一致")
    if sm["recovered_at_end"] != rows[-1]["beacon_heard"]:
        v.append("recovered_at_end 与末拍不一致")
    if sm["csa_sent"] != len(expect_csa):
        v.append(f"csa_sent {sm['csa_sent']} != 独立 {len(expect_csa)}")
    if sm["scan_episode_count"] != len(scan_eps):
        v.append(f"扫频轮次数 {sm['scan_episode_count']} != 独立 {len(scan_eps)}")
    return v


def random_terminal_params(rng):
    return {
        "miss_beats": sorted(rng.sample(range(1, TOTAL_BEATS + 1), rng.randint(0, 5))),
        "scan_threshold": rng.randint(1, TOTAL_BEATS),
        "scan_mode": rng.choice([SCAN_MODE_PER_BEAT, SCAN_MODE_PER_TWO]),
    }


class TestIndependentCheckAndRandom(unittest.TestCase):
    def test_fixed_scenarios_pass_independent_checker(self):
        fixed = [
            (default_config(), default_terminal_config()),
            (cap_switch_payload(), {"miss_beats": [3], "scan_threshold": 2,
                                    "scan_mode": "per_beat"}),
            (cap_switch_payload(), {"miss_beats": [], "scan_threshold": 1,
                                    "scan_mode": "per_beat"}),
            (cap_switch_payload(), {"miss_beats": [3], "scan_threshold": 20,
                                    "scan_mode": "per_two"}),
            (default_config(), {"miss_beats": [6, 14], "scan_threshold": 2,
                                "scan_mode": "per_two"}),
        ]
        for payload, term in fixed:
            cfg = build_config(payload)
            ap = plan(cfg)
            self.assertTrue(ap.feasible, ap.reasons)
            ap_out = result_to_dict(ap)
            params = build_terminal_params({"terminal": term})
            t_out = terminal_to_dict(simulate_terminal(cfg, ap, params))
            bad = independent_terminal_check({**payload, "terminal": term}, t_out, ap_out)
            self.assertEqual(bad, [], f"固定场景独立校验违规：{bad}\npayload={payload}\nterm={term}")

    def test_random_payloads_pass_independent_checker(self):
        rng = random.Random(20261208)
        checked = 0
        for _ in range(200):
            p = default_config()
            p["packets_per_beat"] = rng.choice([20, 40, 50, 80])
            p["max_consecutive_idle"] = rng.randint(0, 4)
            p["start_channel"] = rng.choice([0, 1])
            caps = sorted(rng.sample([20, 25, 40, 60, 80], 3))
            p["channels"] = [
                {"name": "DFS-A", "is_dfs": True, "cap": max(caps[1], 40)},
                {"name": "DFS-B", "is_dfs": True, "cap": max(caps[2], 40)},
                {"name": "BAK", "is_dfs": False, "cap": caps[0]},
            ]
            radar = {}
            for i in (0, 1):
                radar[str(i)] = sorted(rng.sample(range(1, TOTAL_BEATS + 1), rng.randint(0, 4)))
            p["radar_beats"] = radar
            term = random_terminal_params(rng)
            cfg = build_config(p)
            ap = plan(cfg)
            if not ap.feasible:
                continue
            checked += 1
            ap_out = result_to_dict(ap)
            params = build_terminal_params({"terminal": term})
            t_out = terminal_to_dict(simulate_terminal(cfg, ap, params))
            bad = independent_terminal_check({**p, "terminal": term}, t_out, ap_out)
            self.assertEqual(bad, [], f"随机场景独立校验违规：{bad}\np={p}\nterm={term}")
        self.assertGreaterEqual(checked, 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
