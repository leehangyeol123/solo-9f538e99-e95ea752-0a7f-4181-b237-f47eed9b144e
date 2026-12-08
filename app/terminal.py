"""扫码终端跟频演练核心（纯标准库，不依赖 Flask）。

本模块**沿用 engine.plan 已生成的 AP 逐拍安排**（DrillResult.steps），在其上
叠加一个扫码终端的收信/跟频/被动扫频状态机。拍次一律 1 基，与 engine 一致。

AP 侧事实（直接来自已生成安排）：
1. AP 驻留拍（step.action == "TX"）在本拍所在信道发信标；换频拍（SWITCH）
   整机换频、静默，不发信标。
2. CSA 通告：某次**主动**换频（非雷达迫使）发生在第 s 拍时，若其前一拍
   第 s-1 拍是驻留拍（“若能发信标”），则第 s-1 拍的信标携带 CSA：
   目标信道 = 第 s 拍换频后的信道，切换拍 = s。
   - 雷达迫使的换频不预告（即使前一拍驻留也不生成 CSA）。
   - 若换频前一拍本身也是换频拍（静默），则没有机会发 CSA。
3. 终端从 AP 的**起始信道**（cfg.start_channel）开始收听。

终端状态机（每拍先确定本拍收听信道，再判收信，再做拍末状态转移）：
- 终端在某信道上且与 AP 当拍信标同频、且该拍不在“模拟漏听拍次”内，
  才算听到 AP 信标；CSA 搭在信标里，同条件下“实际听到通告”才生效。
- 听到 CSA 后，终端按通告里的切换拍**按时跟频**：切换拍当天把收听信道
  切到目标信道（跟频拍）。若通告因模拟漏听/不在同频而没听到，则不跟频。
- 跟频拍 AP 恰好静默，终端该拍计为漏收（计入最长漏收时长）；但触发扫频
  的连续漏收计数把跟频拍排除在外，**从跟频拍的下一拍重新计数**
  （避免一次正确跟频后不可避免的静默反而触发扫频）。
- 普通漏收使触发计数 +1；连续漏收达到阈值 N 后，**下一拍**开始被动扫频。
- 扫频每拍只听一条信道，按固定轮询顺序 信道①→②→③（索引 0→1→2）
  轮遍三条才重复：
  * scan_mode="per_beat"：每拍换一条（槽位 k -> ORDER[k % 3]）；
  * scan_mode="per_two" ：每条连听两拍再换（k -> ORDER[(k // 2) % 3]）。
  每次扫频轮次都从信道①重新开始轮询。
- 扫频中任一拍听到 AP 信标，立即停止扫频并留在该信道，该拍记为恢复拍。
- 演练结束（第 24 拍）仍未听到信标 => recovered_at_end=False，由页面标出。

注：需求未规定扫频轮询的起始信道，本实现固定每次扫频从信道①开始按
①②③ 轮询（见 README“待补项/口径说明”）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from engine import TOTAL_BEATS, ValidationError

# 扫频轮询顺序：信道①（起始 DFS）→ 信道②（另一 DFS）→ 信道③（非 DFS 备用）
SCAN_ORDER: tuple[int, ...] = (0, 1, 2)
SCAN_MODE_PER_BEAT = "per_beat"   # 每拍换一条
SCAN_MODE_PER_TWO = "per_two"    # 每条连听两拍再换
SCAN_MODES = (SCAN_MODE_PER_BEAT, SCAN_MODE_PER_TWO)

MODE_LABELS = {
    SCAN_MODE_PER_BEAT: "每拍换一条（①→②→③ 轮询）",
    SCAN_MODE_PER_TWO: "每条连听两拍再换（①①→②②→③③）",
}
CIRCLES = ("①", "②", "③")


@dataclass(frozen=True)
class TerminalParams:
    miss_beats: tuple[int, ...]          # 模拟漏听拍次（1 基，排序去重）
    scan_threshold: int                  # 触发扫频的连续漏收拍数 N（>=1）
    scan_mode: str                       # SCAN_MODE_*


@dataclass
class CsaEvent:
    announce_beat: int   # CSA 随信标发出的拍（换频前一拍）
    switch_beat: int    # 通告的切换拍
    channel: int        # 发通告时 AP 所在信道（终端需同频才能听到）
    target: int          # 通告的目标信道

    def to_dict(self, channels) -> dict:
        return {
            "announce_beat": self.announce_beat,
            "switch_beat": self.switch_beat,
            "channel": self.channel,
            "channel_name": channels[self.channel].name,
            "target": self.target,
            "target_name": channels[self.target].name,
        }


@dataclass
class TerminalRow:
    beat: int
    # AP 端
    ap_action: str                 # "TX" 驻留发信标 | "SWITCH" 换频静默
    ap_channel: Optional[int]      # 当拍发信标所在信道；换频静默拍为 None
    ap_from: Optional[int]         # 换频拍：离开的信道
    ap_to: Optional[int]           # 换频拍：到达的信道（= step.channel）
    ap_channel_text: str           # 页面展示用，如 "①" 或 "① → ②"
    csa: Optional[dict]            # 当拍 AP 发出的 CSA（无则 None）
    csa_status: str                # none | received | missed_sim | wrong_channel
    csa_received: bool
    # 终端
    terminal_channel: int          # 本拍终端实际收听的信道
    terminal_channel_name: str
    terminal_mode: str             # 本拍状态：listen 守候 | scan 扫频
    scan_slot: Optional[int]       # 扫频轮次内本拍的槽位序号（0 基）
    scan_started_next: bool        # 本拍末达到阈值、下一拍开始扫频
    follow_beat: bool              # 本拍终端按 CSA 按时跟频
    simulated_miss: bool
    beacon_heard: bool
    miss_streak: int               # 截至本拍的统计性连续漏收长度
    trigger_streak: int            # 截至本拍、计入扫频触发的连续漏收长度
    recovered: bool                # 本拍发生“重新听到信标”的恢复事件
    recovery_via: Optional[str]     # scan | csa | relock
    event: str                     # 中文事件说明


@dataclass
class ScanEpisode:
    start_beat: int                # 扫频第一拍
    end_beat: Optional[int] = None  # 听到信标恢复的拍；末拍仍未恢复则 None
    channels: list = field(default_factory=list)  # 该轮每拍实际监听信道
    recovered: bool = False


@dataclass
class TerminalResult:
    params: TerminalParams
    channels: tuple = ()              # cfg.channels，供序列化取名称
    rows: list[TerminalRow] = field(default_factory=list)
    csa_events: list[CsaEvent] = field(default_factory=list)
    recovery_beats: list[int] = field(default_factory=list)
    recovery_via: dict = field(default_factory=dict)   # beat -> via
    scan_episodes: list[ScanEpisode] = field(default_factory=list)
    longest_miss: int = 0
    miss_beat_count: int = 0
    first_heard_beat: Optional[int] = None
    last_heard_beat: Optional[int] = None
    csa_sent: int = 0
    csa_received_count: int = 0
    follow_count: int = 0
    recovered_at_end: bool = False
    end_terminal_channel: int = 0
    end_miss_streak: int = 0


# --------------------------------------------------------------------------- #
# 参数校验
# --------------------------------------------------------------------------- #
def _as_int(value, field_name: str, errors: list) -> Optional[int]:
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(value)
    except (TypeError, ValueError):
        errors.append(f"{field_name}必须是整数，收到：{value!r}")
        return None


def default_terminal_config() -> dict:
    return {
        "miss_beats": [],
        "scan_threshold": 3,
        "scan_mode": SCAN_MODE_PER_BEAT,
    }


def build_terminal_params(payload: dict) -> TerminalParams:
    """从请求载荷的 ``terminal`` 段（缺省用默认值）校验并构建终端参数。"""
    errors: list[str] = []
    raw = (payload or {}).get("terminal")
    if raw is None:
        raw = default_terminal_config()
    if not isinstance(raw, dict):
        raise ValidationError(["终端演练参数（terminal）必须是对象"])

    miss_raw = raw.get("miss_beats", [])
    if isinstance(miss_raw, str):
        # 容错：前端偶尔直接传文本
        try:
            miss_raw = [int(x) for x in parse_miss_text(miss_raw)]
        except ValueError:
            errors.append("模拟漏听拍次必须是逗号分隔的整数，例如 3, 7")
            miss_raw = []
    if not isinstance(miss_raw, (list, tuple)):
        errors.append("模拟漏听拍次必须是拍次数组，例如 [3]")
        miss_beats: tuple[int, ...] = ()
    else:
        cleaned = []
        for b in miss_raw:
            bi = _as_int(b, "模拟漏听拍次", errors)
            if bi is not None:
                if not 1 <= bi <= TOTAL_BEATS:
                    errors.append(f"模拟漏听拍次 {bi} 超出 1..{TOTAL_BEATS} 范围")
                else:
                    cleaned.append(bi)
        miss_beats = tuple(sorted(set(cleaned)))

    threshold = _as_int(raw.get("scan_threshold", 3),
                        "启动扫频的连续漏收拍数", errors)
    if threshold is not None and not 1 <= threshold <= TOTAL_BEATS:
        errors.append(
            f"启动扫频的连续漏收拍数必须在 1..{TOTAL_BEATS} 之间，收到 {threshold}"
        )

    mode = str(raw.get("scan_mode", SCAN_MODE_PER_BEAT))
    if mode not in SCAN_MODES:
        errors.append(
            f"扫频方式只能是 {SCAN_MODE_PER_BEAT}（每拍换一条）或 "
            f"{SCAN_MODE_PER_TWO}（每条连听两拍再换），收到：{mode!r}"
        )
        mode = SCAN_MODE_PER_BEAT

    if errors:
        raise ValidationError(errors)
    return TerminalParams(
        miss_beats=miss_beats,
        scan_threshold=threshold,  # type: ignore[arg-type]
        scan_mode=mode,
    )


def parse_miss_text(text: str) -> list[int]:
    """把逗号/中文逗号/顿号/空格分隔的拍次文本解析为整数列表。"""
    out = []
    normalized = str(text).replace("，", ",").replace("、", ",").replace(";", ",")
    for chunk in normalized.split(","):
        chunk = chunk.strip()
        if chunk:
            out.append(int(chunk))
    return out


# --------------------------------------------------------------------------- #
# AP 侧 CSA 事实提取
# --------------------------------------------------------------------------- #
def _radar_map(cfg) -> dict[int, set[int]]:
    m: dict[int, set[int]] = {}
    for idx, beats in enumerate(cfg.radar_beats):
        for b in beats:
            m.setdefault(b, set()).add(idx)
    return m


def extract_csa_events(cfg, result) -> list[CsaEvent]:
    """从已生成 AP 安排中提取所有“主动换频 + 前一拍可发信标”的 CSA 通告。"""
    radar_map = _radar_map(cfg)
    steps = result.steps
    events: list[CsaEvent] = []
    for i, step in enumerate(steps):
        if not step.switching or step.beat < 2:
            continue
        s = step.beat                    # 换频拍（1 基）
        prev = steps[i - 1]              # 第 s-1 拍
        if prev.switching:
            continue                     # 前一拍也在换频、静默，无法带 CSA
        old_channel = prev.channel       # 换频前 AP 驻留信道
        if old_channel in radar_map.get(s, set()):
            continue                     # 雷达迫使换频：不预告
        events.append(CsaEvent(
            announce_beat=s - 1,
            switch_beat=s,
            channel=old_channel,
            target=step.channel,
        ))
    return events


def scan_channel_at(mode: str, slot: int) -> int:
    """扫频轮次内第 slot 个监听槽位（0 基）对应的信道索引。"""
    if mode == SCAN_MODE_PER_TWO:
        return SCAN_ORDER[(slot // 2) % len(SCAN_ORDER)]
    return SCAN_ORDER[slot % len(SCAN_ORDER)]


def circle(idx: int) -> str:
    return CIRCLES[idx]


# --------------------------------------------------------------------------- #
# 终端状态机推演
# --------------------------------------------------------------------------- #
def simulate_terminal(cfg, result, params: TerminalParams) -> TerminalResult:
    """对已生成的 AP 安排做终端跟频演练，返回逐拍快照与汇总。"""
    if not result.feasible or len(result.steps) != TOTAL_BEATS:
        raise ValidationError(["AP 安排不可用（无解或拍数不完整），无法叠加终端跟频演练"])

    channels = cfg.channels
    miss_set = set(params.miss_beats)
    csa_events = extract_csa_events(cfg, result)
    csa_at_beat: dict[int, CsaEvent] = {e.announce_beat: e for e in csa_events}

    res = TerminalResult(params=params, channels=channels,
                         csa_events=csa_events,
                         end_terminal_channel=cfg.start_channel)

    tch = cfg.start_channel          # 当前拍终端收听信道（拍首可能被跟频预约覆盖）
    mode = "listen"                 # 当前拍终端模式：listen | scan
    scan_slot = 0                   # 当前扫频拍的槽位（mode == scan 时有效）
    scan_ep: Optional[ScanEpisode] = None
    follow_plan: dict[int, int] = {}  # 切换拍 -> 目标信道（听到 CSA 后预约）

    miss_run = 0                    # 统计性连续漏收
    trigger_streak = 0              # 触发扫频用连续漏收（跟频拍特殊重置）
    follow_executed_beat: Optional[int] = None

    for step in result.steps:
        b = step.beat
        event_parts: list[str] = []
        scan_started_next = False
        follow_beat = False
        recovered = False
        recovery_via: Optional[str] = None

        # ---- 拍首：执行已预约的 CSA 按时跟频 ----
        if b in follow_plan:
            tch = follow_plan.pop(b)
            follow_beat = True
            follow_executed_beat = b
            res.follow_count += 1
            event_parts.append(
                f"按 CSA 于第 {b} 拍按时跟频至信道{circle(tch)}"
                f"（{channels[tch].name}）"
            )

        row_tch = tch               # 本拍实际收听信道
        cur_mode = mode             # 本拍开始时的模式（拍末才转移）
        cur_scan_slot = scan_slot   # 本拍作为扫频槽位的序号（仅 cur_mode=="scan"）

        # ---- AP 当拍事实 ----
        if step.switching:
            prev_step = result.steps[b - 2] if b >= 2 else None
            ap_from_idx = prev_step.channel if prev_step is not None else cfg.start_channel
            ap_to_idx = step.channel
            ap_beacon_ch: Optional[int] = None
            ap_text = f"{circle(ap_from_idx)}→{circle(ap_to_idx)}"
        else:
            ap_from_idx = ap_to_idx = None
            ap_beacon_ch = step.channel
            ap_text = f"{circle(step.channel)}"

        csa = csa_at_beat.get(b)
        csa_dict = csa.to_dict(channels) if csa is not None else None

        # ---- 收信判定 ----
        sim_miss = b in miss_set
        co_channel = ap_beacon_ch is not None and ap_beacon_ch == row_tch
        beacon_heard = bool(co_channel and not sim_miss)

        csa_received = False
        if csa is not None:
            if sim_miss:
                csa_status = "missed_sim"
                event_parts.append(
                    f"AP 本拍在信道{circle(csa.channel)}发 CSA（目标信道"
                    f"{circle(csa.target)}，切换拍第 {csa.switch_beat} 拍），"
                    f"本拍为模拟漏听，终端未收到通告"
                )
            elif csa.channel == row_tch:
                csa_status = "received"
                csa_received = True
                res.csa_received_count += 1
                follow_plan[csa.switch_beat] = csa.target
                event_parts.append(
                    f"在信道{circle(csa.channel)}实际收到 CSA：第 "
                    f"{csa.switch_beat} 拍切换至信道{circle(csa.target)}"
                    f"（{channels[csa.target].name}），到时按时跟频"
                )
            else:
                csa_status = "wrong_channel"
                event_parts.append(
                    f"AP 本拍发 CSA（目标信道{circle(csa.target)}，第 "
                    f"{csa.switch_beat} 拍切换），终端当时在信道"
                    f"{circle(row_tch)}不在同频，未收到"
                )
        else:
            csa_status = "none"

        if sim_miss and co_channel and not beacon_heard:
            event_parts.append("本拍为模拟漏听拍：同频有信标但终端收不到")

        # ---- 漏收计数与恢复判定 ----
        was_missing = miss_run > 0
        if beacon_heard:
            miss_run = 0
            trigger_streak = 0
            res.last_heard_beat = b
            if res.first_heard_beat is None:
                res.first_heard_beat = b
            if was_missing:
                recovered = True
                res.recovery_beats.append(b)
                if cur_mode == "scan" and scan_ep is not None:
                    recovery_via = "scan"
                    scan_ep.channels.append(row_tch)
                    scan_ep.end_beat = b
                    scan_ep.recovered = True
                    scan_ep = None
                    event_parts.append(
                        f"扫频在信道{circle(row_tch)}听到 AP 信标，"
                        f"停止扫频并留在该信道（第 {b} 拍恢复）"
                    )
                elif follow_executed_beat == b - 1:
                    recovery_via = "csa"
                    event_parts.append(
                        f"跟频后在信道{circle(row_tch)}恢复听到 AP 信标"
                        f"（第 {b} 拍）"
                    )
                else:
                    recovery_via = "relock"
                    event_parts.append(
                        f"在信道{circle(row_tch)}恢复听到 AP 信标（第 {b} 拍）"
                    )
                res.recovery_via[b] = recovery_via
            # 听到信标：若正在扫频则停止，留在当前信道
            mode = "listen"
            scan_slot = 0
            tch = row_tch
        else:
            miss_run += 1
            res.miss_beat_count += 1
            res.longest_miss = max(res.longest_miss, miss_run)

            if follow_beat:
                # 跟频拍计入漏收时长；触发计数归零，从下一拍重新计数
                trigger_streak = 0
                event_parts.append(
                    "跟频拍 AP 换频静默，计入漏收时长；"
                    "触发扫频的连续漏收从下一拍重新计数"
                )
            else:
                trigger_streak += 1

            if cur_mode == "scan":
                # 当前扫频槽位未听到：登记并推进到下一槽位（下一拍信道）
                if scan_ep is not None:
                    scan_ep.channels.append(row_tch)
                scan_slot += 1
                tch = scan_channel_at(params.scan_mode, scan_slot)
                if b >= TOTAL_BEATS:
                    event_parts.append(
                        f"扫频收听信道{circle(row_tch)}（槽位 {cur_scan_slot}）"
                        f"未听到信标，演练结束仍未恢复"
                    )
                else:
                    event_parts.append(
                        f"扫频收听信道{circle(row_tch)}（槽位 {cur_scan_slot}）"
                        f"未听到信标，下一拍听信道{circle(tch)}"
                    )
            elif trigger_streak >= params.scan_threshold and b < TOTAL_BEATS:
                # 连续漏收达到阈值：下一拍开始被动扫频
                mode = "scan"
                scan_slot = 0
                scan_started_next = True
                tch = scan_channel_at(params.scan_mode, 0)  # 下一拍首听信道
                scan_ep = ScanEpisode(start_beat=b + 1, channels=[], recovered=False)
                res.scan_episodes.append(scan_ep)
                event_parts.append(
                    f"连续漏收已达阈值 {params.scan_threshold} 拍，"
                    f"下一拍（第 {b + 1} 拍）开始被动扫频，"
                    f"首听信道{circle(tch)}，每拍只听一条"
                )
            elif trigger_streak >= params.scan_threshold and b == TOTAL_BEATS:
                event_parts.append(
                    f"连续漏收在末拍达到阈值 {params.scan_threshold}，"
                    f"但已无下一拍可启动扫频"
                )
                tch = row_tch
            else:
                # 守候漏收：留在原信道继续等
                tch = row_tch

        if not event_parts:
            if beacon_heard:
                event_parts.append(
                    f"在信道{circle(row_tch)}正常听到 AP 信标"
                    + ("，并收到 CSA 通告" if csa_received else "")
                )
            else:
                ap_desc = (f"信道{circle(ap_beacon_ch)}" if ap_beacon_ch is not None
                           else "换频静默")
                event_parts.append(
                    f"终端守候信道{circle(row_tch)}，AP 在{ap_desc}，未听到信标"
                )

        res.rows.append(TerminalRow(
            beat=b,
            ap_action=step.action,
            ap_channel=ap_beacon_ch,
            ap_from=ap_from_idx,
            ap_to=ap_to_idx,
            ap_channel_text=ap_text,
            csa=csa_dict,
            csa_status=csa_status,
            csa_received=csa_received,
            terminal_channel=row_tch,
            terminal_channel_name=channels[row_tch].name,
            terminal_mode=cur_mode,
            scan_slot=cur_scan_slot if cur_mode == "scan" else None,
            scan_started_next=scan_started_next,
            follow_beat=follow_beat,
            simulated_miss=sim_miss,
            beacon_heard=beacon_heard,
            miss_streak=miss_run,
            trigger_streak=trigger_streak,
            recovered=recovered,
            recovery_via=recovery_via,
            event="；".join(event_parts),
        ))

    res.csa_sent = len(csa_events)
    res.recovered_at_end = bool(res.rows and res.rows[-1].beacon_heard)
    res.end_terminal_channel = res.rows[-1].terminal_channel if res.rows else cfg.start_channel
    res.end_miss_streak = res.rows[-1].miss_streak if res.rows else 0
    for ep in res.scan_episodes:
        if ep.end_beat is None:
            ep.recovered = False
    return res


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def terminal_to_dict(res: TerminalResult) -> dict:
    chs = res.channels
    return {
        "params": {
            "miss_beats": list(res.params.miss_beats),
            "scan_threshold": res.params.scan_threshold,
            "scan_mode": res.params.scan_mode,
            "scan_mode_label": MODE_LABELS[res.params.scan_mode],
        },
        "csa_events": [e.to_dict(chs) for e in res.csa_events],
        "summary": {
            "longest_miss": res.longest_miss,
            "miss_beat_count": res.miss_beat_count,
            "heard_beat_count": TOTAL_BEATS - res.miss_beat_count,
            "first_heard_beat": res.first_heard_beat,
            "last_heard_beat": res.last_heard_beat,
            "recovery_beats": res.recovery_beats,
            "recovery_via": {str(k): v for k, v in res.recovery_via.items()},
            "scan_episode_count": len(res.scan_episodes),
            "scan_episodes": [
                {
                    "start_beat": ep.start_beat,
                    "end_beat": ep.end_beat,
                    "channels": ep.channels,
                    "channel_names": [chs[i].name for i in ep.channels],
                    "recovered": ep.recovered,
                }
                for ep in res.scan_episodes
            ],
            "csa_sent": res.csa_sent,
            "csa_received": res.csa_received_count,
            "csa_missed": res.csa_sent - res.csa_received_count,
            "follow_count": res.follow_count,
            "recovered_at_end": res.recovered_at_end,
            "unrecovered_at_end": not res.recovered_at_end,
            "end_terminal_channel": res.end_terminal_channel,
            "end_terminal_channel_name": chs[res.end_terminal_channel].name,
            "end_miss_streak": res.end_miss_streak,
        },
        "rows": [
            {
                "beat": r.beat,
                "ap_action": r.ap_action,
                "ap_channel": r.ap_channel,
                "ap_from": r.ap_from,
                "ap_to": r.ap_to,
                "ap_channel_text": r.ap_channel_text,
                "csa": r.csa,
                "csa_status": r.csa_status,
                "csa_received": r.csa_received,
                "terminal_channel": r.terminal_channel,
                "terminal_channel_name": r.terminal_channel_name,
                "terminal_mode": r.terminal_mode,
                "scan_slot": r.scan_slot,
                "scan_started_next": r.scan_started_next,
                "follow_beat": r.follow_beat,
                "simulated_miss": r.simulated_miss,
                "beacon_heard": r.beacon_heard,
                "miss_streak": r.miss_streak,
                "trigger_streak": r.trigger_streak,
                "recovered": r.recovered,
                "recovery_via": r.recovery_via,
                "event": r.event,
            }
            for r in res.rows
        ],
    }


def run_terminal_drill(payload: dict):
    """便捷入口：载荷 -> (cfg, ap_result, terminal_result | None)。

    AP 安排无解时第三项为 None，由调用方决定如何返回。
    """
    from engine import build_config, plan

    cfg = build_config(payload)
    ap_result = plan(cfg)
    if not ap_result.feasible:
        return cfg, ap_result, None
    params = build_terminal_params(payload)
    term = simulate_terminal(cfg, ap_result, params)
    return cfg, ap_result, term
