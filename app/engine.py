"""DFS 单 AP 换频演练核心引擎（纯标准库实现，不依赖 Flask）。

业务规则（拍次均从 1 开始计）：
1. 共 3 条信道：2 条 DFS 信道（需 CAC，连续 3 拍检测通过才可启用），
   1 条非 DFS 备用信道（带宽/发包上限较低，无需 CAC）。
2. 演练从一条“已通过检测”的 DFS 信道开始，第 1 拍即可在该信道发包。
3. 主射频每拍要么驻留当前信道发包，要么执行换频；换频占一整拍，该拍不发包。
4. 另有一条独立监听射频，每拍可对一条空闲 DFS 信道做 1 拍 CAC；
   同一 DFS 信道连续 3 拍完成 CAC 才视为检测通过（通过后保持，除非遇雷达作废）。
   某拍没对它做 CAC（换监听目标 / 没安排监听），连续进度中断、归零重计。
5. 某 DFS 信道在指定拍次遇雷达：从当拍起禁用 4 拍（当拍 + 随后 3 拍），
   其 CAC 检测进度和已通过结果一并作废；期满后必须重新做满 3 拍 CAC 才能再启用。
   当前正在使用的信道遇雷达时，当拍必须立刻换频（该拍按换频处理，不发包）。
6. 当拍计划发出但实际没发出的包（换频拍、停发拍、超信道上限部分）一律按丢失计。
7. 连续停发（连续零送达拍数）不得超过用户给定上限；末拍（第 24 拍）必须发完当拍的包。
8. 目标：在满足全部硬约束前提下，最大化 24 拍实际送达总量，并列时换频次数最少、
   最长停发最短。找不到合格安排时返回卡点说明。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

TOTAL_BEATS = 24
CAC_REQUIRED_BEATS = 3
RADAR_BLOCK_BEATS = 4  # 当拍 + 后续 3 拍
MAX_NODES = 2_000_000  # 搜索节点保护上限，防止极端输入爆炸


class ValidationError(ValueError):
    """参数校验错误，messages 为面向用户的中文说明列表。"""

    def __init__(self, messages):
        if isinstance(messages, str):
            messages = [messages]
        self.messages = list(messages)
        super().__init__("; ".join(self.messages))


@dataclass(frozen=True)
class Channel:
    idx: int
    name: str
    is_dfs: bool
    cap: int  # 该信道每拍发包上限（备用信道带宽较低 => 上限较低）

    @property
    def kind(self) -> str:
        return "DFS" if self.is_dfs else "备用"


@dataclass(frozen=True)
class DrillConfig:
    packets_per_beat: int
    max_consecutive_idle: int
    start_channel: int
    channels: tuple[Channel, ...]
    # radar_beats[idx] 为该 DFS 信道遇雷达的拍次列表（1 基，已排序去重）
    radar_beats: tuple[tuple[int, ...], ...]

    @property
    def total_beats(self) -> int:
        return TOTAL_BEATS


@dataclass
class BeatStep:
    """逐拍回放所需的完整快照。"""

    beat: int
    action: str            # "TX" 驻留发包 | "SWITCH" 换频
    channel: int           # 本拍结束后主射频所在信道
    channel_name: str
    monitor: Optional[int]      # 本拍监听射频做 CAC 的 DFS 信道（无则 None）
    monitor_name: Optional[str]
    radar_hit: Optional[int]    # 本拍遇雷达的信道（无则 None）
    demand: int
    sent: int
    lost: int
    switching: bool
    blocked_channels: list     # 本拍处于禁用状态的信道 idx 列表
    cac_progress: dict         # idx -> 连续 CAC 拍数（0..3）
    cac_passed: list           # 已通过检测的 DFS 信道 idx
    stop_streak: int           # 截至本拍的连续停发长度
    note: str


@dataclass
class DrillResult:
    feasible: bool
    steps: list = field(default_factory=list)
    delivered: int = 0
    total_demand: int = 0
    total_lost: int = 0
    longest_idle: int = 0
    switch_count: int = 0
    reasons: list = field(default_factory=list)
    node_count: int = 0
    truncated: bool = False


# --------------------------------------------------------------------------- #
# 校验与配置构建
# --------------------------------------------------------------------------- #
def _as_int(value, field_name: str, errors: list) -> Optional[int]:
    try:
        if isinstance(value, bool):  # bool 是 int 子类，显式拒绝
            raise ValueError
        return int(value)
    except (TypeError, ValueError):
        errors.append(f"{field_name}必须是整数，收到：{value!r}")
        return None


def build_config(payload: dict) -> DrillConfig:
    """把前端 JSON 载荷校验并转换为 DrillConfig。"""
    errors: list[str] = []
    payload = payload or {}

    ppb = _as_int(payload.get("packets_per_beat"), "每拍扫码包数", errors)
    max_idle = _as_int(payload.get("max_consecutive_idle"), "连续停发上限", errors)
    start = _as_int(payload.get("start_channel"), "起始信道", errors)

    raw_channels = payload.get("channels")
    if not isinstance(raw_channels, list) or len(raw_channels) != 3:
        raise ValidationError("必须且只能配置 3 条信道（2 条 DFS + 1 条非 DFS 备用）")

    channels = []
    dfs_indices = []
    for i, ch in enumerate(raw_channels):
        name = str(ch.get("name", f"信道{i + 1}"))[:20]
        is_dfs = bool(ch.get("is_dfs"))
        cap = _as_int(ch.get("cap"), f"信道「{name}」发包上限", errors)
        if cap is not None and cap < 0:
            errors.append(f"信道「{name}」发包上限不能为负")
            cap = None
        channels.append(Channel(idx=i, name=name, is_dfs=is_dfs, cap=cap or 0))
        if is_dfs:
            dfs_indices.append(i)

    if sorted(dfs_indices) != [0, 1]:
        errors.append("信道配置必须为前 2 条 DFS 信道、第 3 条非 DFS 备用信道")
    if channels[2].is_dfs:
        errors.append("第 3 条信道必须是非 DFS 备用信道")

    if ppb is not None and ppb <= 0:
        errors.append("每拍扫码包数必须为正整数")
    if max_idle is not None and max_idle < 0:
        errors.append("连续停发上限不能为负数")
    if start is not None and start not in (0, 1):
        errors.append("起始信道必须是两条 DFS 信道之一（编号 1 或 2）")

    raw_radar = payload.get("radar_beats") or {}
    radar_lists: list[tuple[int, ...]] = [(), (), ()]
    if not isinstance(raw_radar, dict):
        errors.append("雷达拍次必须按信道编号提供")
        raw_radar = {}
    for i in (0, 1):
        beats = raw_radar.get(str(i), raw_radar.get(i, ())) or ()
        if not isinstance(beats, (list, tuple)):
            errors.append(f"DFS 信道「{channels[i].name}」的雷达拍次格式不正确")
            continue
        cleaned = []
        for b in beats:
            bi = _as_int(b, f"信道「{channels[i].name}」雷达拍次", errors)
            if bi is not None:
                if not 1 <= bi <= TOTAL_BEATS:
                    errors.append(
                        f"信道「{channels[i].name}」雷达拍次 {bi} 超出 1..{TOTAL_BEATS} 范围"
                    )
                else:
                    cleaned.append(bi)
        radar_lists[i] = tuple(sorted(set(cleaned)))

    if errors:
        raise ValidationError(errors)

    # 备用信道带宽更低：上限若不低于任一 DFS 信道，给出提示但不强制报错，
    # 仅在前端默认值层面保证；这里只做强约束校验。
    cfg = DrillConfig(
        packets_per_beat=ppb,
        max_consecutive_idle=max_idle,
        start_channel=start,
        channels=tuple(channels),
        radar_beats=tuple(radar_lists),
    )
    return cfg


def default_config() -> dict:
    """前端默认表单值。"""
    return {
        "packets_per_beat": 50,
        "max_consecutive_idle": 2,
        "start_channel": 0,
        "channels": [
            {"name": "DFS-5250 (ch52)", "is_dfs": True, "cap": 60},
            {"name": "DFS-5570 (ch116)", "is_dfs": True, "cap": 60},
            {"name": "备用-2412 (ch1)", "is_dfs": False, "cap": 25},
        ],
        "radar_beats": {
            "0": [6],
            "1": [14],
        },
    }


# --------------------------------------------------------------------------- #
# 状态推演
# --------------------------------------------------------------------------- #
def _radar_map(cfg: DrillConfig) -> dict:
    """beat(1基) -> 本拍遇雷达的信道集合。"""
    m: dict[int, set] = {}
    for idx, beats in enumerate(cfg.radar_beats):
        for b in beats:
            m.setdefault(b, set()).add(idx)
    return m


def _blocked_at(beat: int, cfg: DrillConfig, radar_map: dict) -> set:
    """本拍处于雷达禁用窗口内的信道集合。窗口 [r, r+3] 共 4 拍。"""
    blocked = set()
    for r, idxs in radar_map.items():
        if r <= beat < r + RADAR_BLOCK_BEATS:
            blocked.update(idxs)
    return blocked


def _dfs_candidates(cfg: DrillConfig):
    return [c.idx for c in cfg.channels if c.is_dfs]


def plan(cfg: DrillConfig) -> DrillResult:
    """带备忘录的深度优先搜索，返回最优可行安排或卡点说明。"""
    radar_map = _radar_map(cfg)
    dfs_ids = _dfs_candidates(cfg)
    total_demand = cfg.packets_per_beat * TOTAL_BEATS

    # 初始状态：起始 DFS 信道已通过检测；另一条 DFS 进度 0；备用无需 CAC。
    passed0 = frozenset({cfg.start_channel})
    cac0 = tuple(CAC_REQUIRED_BEATS if i == cfg.start_channel else 0 for i in dfs_ids)
    # 状态 = (已拍数, 主射频信道, 各DFS连续CAC拍数, 通过CAC集合, 连续停发长度)
    initial = (0, cfg.start_channel, cac0, passed0, 0)

    memo: dict = {}
    node_count = 0
    truncated = False
    # 记录剪枝原因（去重计数），找不到可行解时用于诊断
    reason_counter: dict[str, int] = {}

    def fail(reason: str):
        reason_counter[reason] = reason_counter.get(reason, 0) + 1

    def transitions(state):
        """生成 (next_state, 本拍动作信息 dict) 的合法后继。"""
        nonlocal node_count
        t, cur, cac, passed, streak = state
        beat = t + 1
        blocked = _blocked_at(beat, cfg, radar_map)
        radars = radar_map.get(beat, set())
        ch = cfg.channels

        # ---- 雷达事件先作用于本拍 ----
        new_passed = set(passed)
        new_cac = list(cac)
        for idx in radars:
            if idx in dfs_ids:
                new_passed.discard(idx)
                new_cac[dfs_ids.index(idx)] = 0

        # ---- 主射频动作 ----
        actions = []  # (action, target_idx, switching, sent, lost)
        if cur in radars:
            # 当前信道遇雷达：当拍必须换频，不发包
            for tgt in range(3):
                if tgt == cur or tgt in blocked:
                    continue
                if ch[tgt].is_dfs and tgt not in new_passed:
                    continue  # DFS 未通过 CAC 不能切
                actions.append(("SWITCH", tgt, True, 0, cfg.packets_per_beat))
            if not actions:
                fail(f"第 {beat} 拍当前信道「{ch[cur].name}」遇雷达，但无可用换频目标"
                     f"（其余信道禁用或 DFS 未完成 CAC）")
        else:
            # 驻留发包
            if cur not in blocked:
                sent = min(cfg.packets_per_beat, ch[cur].cap)
                actions.append(("TX", cur, False, sent, cfg.packets_per_beat - sent))
            # 主动换频
            for tgt in range(3):
                if tgt == cur or tgt in blocked:
                    continue
                if ch[tgt].is_dfs and tgt not in new_passed:
                    continue
                actions.append(("SWITCH", tgt, True, 0, cfg.packets_per_beat))

        # ---- 监听射频候选在每个动作内按其目标信道生成（仅空闲、未禁用的 DFS）----
        for action, tgt, switching, sent, lost in actions:
            new_streak = 0 if sent > 0 else streak + 1
            if new_streak > cfg.max_consecutive_idle:
                kind = "换频" if switching else "停发"
                fail(f"第 {beat} 拍{kind}导致连续停发 {new_streak} 拍，"
                     f"超过上限 {cfg.max_consecutive_idle}")
                continue
            # 末拍必须发完当拍全部包
            if beat == TOTAL_BEATS and sent < cfg.packets_per_beat:
                fail(f"末拍（第 {TOTAL_BEATS} 拍）未能发完当拍 {cfg.packets_per_beat} 个包"
                     f"（实际 {sent} 个）")
                continue

            # 独立监听射频：可监听一条空闲（非本拍主用）且未被雷达禁用的 DFS 信道
            monitor_choices = [None]
            for idx in dfs_ids:
                if idx != tgt and idx not in blocked:
                    monitor_choices.append(idx)

            for m_idx in monitor_choices:
                cac_after = list(new_cac)
                passed_after = set(new_passed)
                for k, idx in enumerate(dfs_ids):
                    if m_idx is not None and idx == m_idx:
                        # 对该空闲 DFS 完成 1 拍 CAC
                        cac_after[k] = min(CAC_REQUIRED_BEATS, cac_after[k] + 1)
                        if cac_after[k] >= CAC_REQUIRED_BEATS:
                            passed_after.add(idx)
                    elif idx not in passed_after:
                        # 未通过且本拍没继续做 CAC：连续进度中断归零
                        # （已通过的保持 3/3，除非遇雷达已在前面作废）
                        cac_after[k] = 0
                    # 已通过且未监听：进度维持 3，状态保持
                # 保证展示一致：已通过的信道进度一律显示满格
                for k, idx in enumerate(dfs_ids):
                    if idx in passed_after:
                        cac_after[k] = CAC_REQUIRED_BEATS
                next_state = (
                    t + 1,
                    tgt,
                    tuple(cac_after),
                    frozenset(passed_after),
                    new_streak,
                )
                yield next_state, {
                    "action": action,
                    "target": tgt,
                    "switching": switching,
                    "sent": sent,
                    "lost": lost,
                    "monitor": m_idx,
                    "blocked": tuple(sorted(blocked)),
                    "radars": tuple(sorted(radars)),
                    "cac_after": tuple(cac_after),
                    "passed_after": frozenset(passed_after),
                    "streak_after": new_streak,
                    "monitor_used": 1 if m_idx is not None else 0,
                    "cac_sum": sum(cac_after),
                }

    def search(state):
        """返回 (送达, 换频次, 最长停发, 监听拍数, CAC 进度累计, 路径链)；不可行 None。

        优化优先级：送达最大 → 换频最少 → 最长停发最短 → 监听拍数最多 → CAC 累计最高。
        路径链为 (info, next_state, 子路径链) 的嵌套元组，终点是空元组 ()。
        """
        nonlocal node_count, truncated
        node_count += 1
        if node_count > MAX_NODES:
            truncated = True
            return None
        t = state[0]
        if t == TOTAL_BEATS:
            return (0, 0, 0, 0, 0, ())  # 可行路径终点
        if state in memo:
            return memo[state]

        best = None
        for next_state, info in transitions(state):
            sub = search(next_state)
            if sub is None:
                continue
            delivered_v = info["sent"] + sub[0]
            switches_v = (1 if info["switching"] else 0) + sub[1]
            idle_v = max(info["streak_after"], sub[2])
            monitor_v = info["monitor_used"] + sub[3]
            cac_v = info["cac_sum"] + sub[4]
            # 比较键：送达最大、换频最少、停发最短、监听最多、CAC 累计最高
            key = (delivered_v, -switches_v, -idle_v, monitor_v, cac_v)
            if best is None or key > best[0]:
                best = (key, (delivered_v, switches_v, idle_v, monitor_v, cac_v,
                              (info, next_state, sub[5])))

        if best is None:
            memo[state] = None
            return None
        memo[state] = best[1]
        return memo[state]

    res = search(initial)

    if res is None:
        reasons = _diagnose(cfg, radar_map, reason_counter, truncated)
        return DrillResult(
            feasible=False,
            reasons=reasons,
            node_count=node_count,
            truncated=truncated,
            total_demand=total_demand,
        )

    # ---- 路径重建 ----
    steps = []
    state = initial
    delivered = 0
    switches = 0
    longest_idle = 0
    while state[0] < TOTAL_BEATS:
        cached = memo[state]
        info, next_state, _subchain = cached[5]
        beat = state[0] + 1
        tgt = info["target"]
        m_idx = info["monitor"]
        radar_hit = info["radars"][0] if info["radars"] else None
        note_parts = []
        if info["switching"]:
            note_parts.append(f"换频至「{cfg.channels[tgt].name}」，本拍不发包")
            switches += 1
        if radar_hit is not None:
            note_parts.append(
                f"信道「{cfg.channels[radar_hit].name}」遇雷达，禁用 {RADAR_BLOCK_BEATS} 拍，CAC 作废"
            )
        if m_idx is not None:
            prog = info["cac_after"][dfs_ids.index(m_idx)]
            note_parts.append(f"监听「{cfg.channels[m_idx].name}」CAC 连续 {prog}/{CAC_REQUIRED_BEATS} 拍")
        if not info["switching"] and info["sent"] > 0:
            note_parts.append(f"驻留发包 {info['sent']} 个")
        if info["lost"] > 0 and not info["switching"]:
            note_parts.append(f"信道上限导致 {info['lost']} 个包丢失")

        steps.append(BeatStep(
            beat=beat,
            action=info["action"],
            channel=tgt,
            channel_name=cfg.channels[tgt].name,
            monitor=m_idx,
            monitor_name=cfg.channels[m_idx].name if m_idx is not None else None,
            radar_hit=radar_hit,
            demand=cfg.packets_per_beat,
            sent=info["sent"],
            lost=info["lost"],
            switching=info["switching"],
            blocked_channels=list(info["blocked"]),
            cac_progress={dfs_ids[k]: v for k, v in enumerate(info["cac_after"])},
            cac_passed=sorted(info["passed_after"]),
            stop_streak=info["streak_after"],
            note="；".join(note_parts) or "驻留",
        ))
        delivered += info["sent"]
        longest_idle = max(longest_idle, info["streak_after"])
        state = next_state

    return DrillResult(
        feasible=True,
        steps=steps,
        delivered=delivered,
        total_demand=total_demand,
        total_lost=total_demand - delivered,
        longest_idle=longest_idle,
        switch_count=switches,
        node_count=node_count,
        truncated=truncated,
    )


# --------------------------------------------------------------------------- #
# 不可行诊断
# --------------------------------------------------------------------------- #
def _diagnose(cfg: DrillConfig, radar_map: dict, reason_counter: dict,
              truncated: bool) -> list[str]:
    """搜索失败后做结构化诊断，指出卡点。"""
    reasons: list[str] = []
    if truncated:
        reasons.append(f"搜索空间超过 {MAX_NODES:,} 个节点被截断，可尝试放宽连续停发上限或减少雷达事件")

    # 1) 起始信道首拍即遇雷达：当拍必须换频 => 第 1 拍必停发，
    #    而另一条 DFS 未做 CAC、备用是唯一选择
    start = cfg.start_channel
    if 1 in radar_map and start in radar_map[1]:
        others = [c for c in cfg.channels if c.idx != start]
        usable = [c for c in others if not c.is_dfs]  # DFS 首拍不可能已通过
        if not usable:
            reasons.append("起始 DFS 信道第 1 拍即遇雷达，且没有可立即切换的非 DFS 备用信道")
        else:
            reasons.append(
                "起始 DFS 信道第 1 拍即遇雷达：第 1 拍必须换频停发，只能先切到非 DFS 备用信道，"
                "DFS 信道需重新连续做满 3 拍 CAC 才能恢复"
            )

    # 2) 同拍多条 DFS 同时遇雷达
    for beat, idxs in sorted(radar_map.items()):
        if len([i for i in idxs if cfg.channels[i].is_dfs]) >= 2:
            reasons.append(f"第 {beat} 拍两条 DFS 信道同时遇雷达，当拍只能依赖非 DFS 备用信道")

    # 3) 备用信道带宽不足以满足末拍全发要求
    backup = next(c for c in cfg.channels if not c.is_dfs)
    if backup.cap < cfg.packets_per_beat:
        reasons.append(
            f"末拍必须发完 {cfg.packets_per_beat} 个包，但非 DFS 备用信道「{backup.name}」"
            f"每拍上限仅 {backup.cap}；若末拍被迫使用备用信道则无解"
        )

    # 4) 雷达窗口重叠导致 DFS 长期不可用，CAC 永远做不满 3 拍
    dfs = _dfs_candidates(cfg)
    for idx in dfs:
        beats = sorted(cfg.radar_beats[idx])
        # 找禁用窗口之后剩余的连续可用拍数
        last_block_end = max((r + RADAR_BLOCK_BEATS for r in beats), default=0)
        free_after = max(0, TOTAL_BEATS - max(0, last_block_end - 1))
        if beats and free_after < CAC_REQUIRED_BEATS:
            reasons.append(
                f"DFS 信道「{cfg.channels[idx].name}」最后一次雷达禁用结束后只剩 {free_after} 拍，"
                f"不足以重新完成 {CAC_REQUIRED_BEATS} 拍 CAC，该信道后续无法再启用"
            )

    # 5) 连续停发上限为 0 时，任何换频拍（含遇雷达强制换频）都违规
    if cfg.max_consecutive_idle <= 0:
        if any(cfg.radar_beats[i] for i in dfs):
            reasons.append("连续停发上限为 0，但遇雷达的当拍必须换频停发，至少产生 1 个停发拍，无解")
        else:
            reasons.append("连续停发上限为 0，任何换频动作都会违规，只能全程驻留起始信道；"
                           "若起始信道遇雷达则无解")

    # 6) 备用 + DFS 全部上限为 0
    if all(c.cap <= 0 for c in cfg.channels):
        reasons.append("全部信道每拍发包上限为 0，任何拍都无法发包")

    # 汇总搜索过程中最常见的直接剪枝原因
    if reason_counter:
        top = sorted(reason_counter.items(), key=lambda kv: -kv[1])[:3]
        for reason, cnt in top:
            tagged = f"{reason}（搜索中出现 {cnt} 次）"
            if tagged not in reasons:
                reasons.append(tagged)

    if not reasons:
        reasons.append("未找到满足全部硬约束（连续停发上限、末拍全发、CAC 与雷达禁用）的安排，"
                       "请尝试放宽连续停发上限或调整雷达拍次")
    return reasons


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def result_to_dict(result: DrillResult) -> dict:
    return {
        "feasible": result.feasible,
        "summary": {
            "delivered": result.delivered,
            "total_demand": result.total_demand,
            "total_lost": result.total_lost,
            "longest_idle": result.longest_idle,
            "switch_count": result.switch_count,
            "node_count": result.node_count,
            "truncated": result.truncated,
        },
        "steps": [
            {
                "beat": s.beat,
                "action": s.action,
                "channel": s.channel,
                "channel_name": s.channel_name,
                "monitor": s.monitor,
                "monitor_name": s.monitor_name,
                "radar_hit": s.radar_hit,
                "demand": s.demand,
                "sent": s.sent,
                "lost": s.lost,
                "switching": s.switching,
                "blocked_channels": s.blocked_channels,
                "cac_progress": s.cac_progress,
                "cac_passed": s.cac_passed,
                "stop_streak": s.stop_streak,
                "note": s.note,
            }
            for s in result.steps
        ],
        "reasons": result.reasons,
    }
