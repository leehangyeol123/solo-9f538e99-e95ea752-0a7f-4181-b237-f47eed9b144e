"""独立重放校验器 + 随机差分测试。

不读取引擎内部状态，只消费 result_to_dict 的输出，按业务规则独立重放核对。
运行：python3 tests/test_independent_replay.py
"""

import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from engine import (  # noqa: E402
    CAC_REQUIRED_BEATS,
    RADAR_BLOCK_BEATS,
    TOTAL_BEATS,
    build_config,
    default_config,
    plan,
    result_to_dict,
)


def independent_validate(payload: dict, out: dict) -> list[str]:
    """仅依据输入参数与输出逐拍数据，独立核对规则，返回违规说明列表（空=通过）。"""
    violations = []
    cfg = build_config(payload)
    if not out["feasible"]:
        return violations  # 无解输出不做逐拍核对，只核对有解场景

    steps = out["steps"]
    if len(steps) != TOTAL_BEATS:
        violations.append(f"拍数 {len(steps)} != {TOTAL_BEATS}")

    # 独立维护的事实状态
    passed = {cfg.start_channel}          # 已通过 CAC 的 DFS
    cac_streak = {0: 0, 1: 0}
    cac_streak[cfg.start_channel] = CAC_REQUIRED_BEATS
    current = cfg.start_channel
    stop_streak = 0
    total_sent = total_lost = switches = longest = 0

    for s in steps:
        beat = s["beat"]
        # 雷达窗口
        blocked = set()
        for idx, rbeats in enumerate(cfg.radar_beats):
            for r in rbeats:
                if r <= beat < r + RADAR_BLOCK_BEATS:
                    blocked.add(idx)

        # 雷达当拍：CAC 作废
        for idx, rbeats in enumerate(cfg.radar_beats):
            if beat in rbeats and idx in (0, 1):
                passed.discard(idx)
                cac_streak[idx] = 0

        target = s["channel"]
        is_switch = s["switching"]

        # 动作合法性
        if is_switch:
            switches += 1
            if target == current:
                violations.append(f"第 {beat} 拍标记换频但目标=当前信道 {target}")
            if s["sent"] != 0 or s["lost"] != cfg.packets_per_beat:
                violations.append(f"第 {beat} 拍换频拍必须零发包且全量计丢")
            current = target
        else:
            if target != current:
                violations.append(f"第 {beat} 拍驻留信道与主射频状态不一致")
            cap = cfg.channels[target].cap
            if s["sent"] != min(cfg.packets_per_beat, cap):
                violations.append(f"第 {beat} 拍送达 {s['sent']} 与信道上限 {cap} 不符")
            if s["sent"] + s["lost"] != cfg.packets_per_beat:
                violations.append(f"第 {beat} 拍送达+丢失 != 需求")

        # 主射频所在信道不得处于禁用
        if target in blocked:
            violations.append(f"第 {beat} 拍主射频位于禁用信道 {target}")
        # DFS 启用（换频目标或驻留）前必须已通过
        if cfg.channels[target].is_dfs and target not in passed:
            violations.append(f"第 {beat} 拍启用了未通过 CAC 的 DFS 信道 {target}")

        # 监听/CAC 独立重算
        mon = s["monitor"]
        if mon is not None:
            if mon == target:
                violations.append(f"第 {beat} 拍监听了主用信道（非空闲）")
            if mon in blocked:
                violations.append(f"第 {beat} 拍监听了禁用信道 {mon}")
            if mon not in (0, 1):
                violations.append(f"第 {beat} 拍监听目标不是 DFS")
            cac_streak[mon] = min(CAC_REQUIRED_BEATS, cac_streak[mon] + 1)
            if cac_streak[mon] >= CAC_REQUIRED_BEATS:
                passed.add(mon)
        # 未监听且未通过的 DFS：连续进度应归零
        for idx in (0, 1):
            if idx != mon and idx not in passed:
                cac_streak[idx] = 0
        # 输出快照必须与独立重算一致（兼容整数/字符串键）
        prog = {int(k): v for k, v in s["cac_progress"].items()}
        for idx in (0, 1):
            expect = CAC_REQUIRED_BEATS if idx in passed else cac_streak[idx]
            if prog[idx] != expect:
                violations.append(
                    f"第 {beat} 拍信道 {idx} CAC 进度输出 {prog[idx]} "
                    f"!= 独立重算 {expect}")
        if sorted(passed) != s["cac_passed"]:
            violations.append(f"第 {beat} 拍通过集合 {s['cac_passed']} != 独立重算 {sorted(passed)}")
        if sorted(blocked) != sorted(s["blocked_channels"]):
            violations.append(f"第 {beat} 拍禁用集合不一致")

        # 停发 streak
        stop_streak = 0 if s["sent"] > 0 else stop_streak + 1
        if stop_streak != s["stop_streak"]:
            violations.append(f"第 {beat} 拍停发 streak 不一致")
        if stop_streak > cfg.max_consecutive_idle:
            violations.append(f"第 {beat} 拍连续停发 {stop_streak} 超上限 {cfg.max_consecutive_idle}")
        longest = max(longest, stop_streak)
        total_sent += s["sent"]
        total_lost += s["lost"]

    # 末拍全发
    if steps[-1]["sent"] != cfg.packets_per_beat:
        violations.append("末拍未发完当拍全部包")
    # 汇总一致性
    sm = out["summary"]
    if sm["delivered"] != total_sent:
        violations.append("汇总送达量与逐拍之和不符")
    if sm["total_lost"] != total_lost:
        violations.append("汇总丢失量与逐拍之和不符")
    if sm["switch_count"] != switches:
        violations.append("汇总换频次数与逐拍不符")
    if sm["longest_idle"] != longest:
        violations.append("汇总最长停发与逐拍不符")
    if total_sent + total_lost != cfg.packets_per_beat * TOTAL_BEATS:
        violations.append("送达+丢失 != 总需求")
    return violations


def random_payload(rng: random.Random) -> dict:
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
        n = rng.randint(0, 4)
        radar[str(i)] = sorted(rng.sample(range(1, TOTAL_BEATS + 1), n))
    p["radar_beats"] = radar
    return p


def main():
    rng = random.Random(20261208)
    # 固定场景
    fixed = [
        default_config(),
        {**default_config(), "radar_beats": {"0": [1], "1": [4]}},
        {**default_config(), "radar_beats": {"0": [22], "1": [22]}},
        {**default_config(), "max_consecutive_idle": 0},
    ]
    feasible_checked = 0
    for p in fixed + [random_payload(rng) for _ in range(300)]:
        out = result_to_dict(plan(build_config(p)))
        if out["feasible"]:
            feasible_checked += 1
            bad = independent_validate(p, out)
            if bad:
                print("❌ 独立校验发现违规：")
                for b in bad:
                    print("  -", b)
                print("输入：", p)
                sys.exit(1)
    print(f"✅ {feasible_checked} 个可行安排全部通过独立重放校验（含 {len(fixed)} 个固定场景）")


if __name__ == "__main__":
    main()
