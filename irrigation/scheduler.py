"""分区灌溉调度核心（纯函数、仅依赖标准库，便于单元测试）。

时间模型
--------
所有时间均为相对起点的“分钟序号”（非负整数），窗口为闭区间 [start, end]，
end 表示最后一个可灌溉的分钟。

调度规则
--------
1. 每分钟同时开启的阀门流量之和不得超过水泵每分钟供水上限 pump_limit。
2. 只能在分区的时间窗内灌水。
3. 按优先级（priority 数值越小优先级越高）尽量多完成：先满足高优先级，
   再用剩余供水能力安排低优先级；同优先级内按分区编号确定次序。
4. 同优先级尽量少启停：每个分区把需要的分钟数安排成尽量少的连续时间段，
   无法整段时优先取最长的连续可行段。
5. 每分钟每分区至多灌水一个流量单位；最后一分钟只补剩余水量，避免超灌。
"""

from __future__ import annotations

from typing import Dict, List, Optional


def _choose_minutes(
    need: int,
    window_start: int,
    window_end: int,
    occupied: Dict[int, float],
    flow: float,
    pump_limit: float,
    prefer_from: Optional[int],
    frozen_minutes: Optional[set] = None,
) -> List[int]:
    """在窗口内选出 ``need`` 个可行分钟，优先组成最少的连续时间段。

    ``occupied[m]`` 为第 m 分钟已被高优先级分区占用的流量；
    可行分钟需满足 occupied[m] + flow <= pump_limit。
    ``frozen_minutes`` 中的分钟已结算，任何情况下都不能再安排。

    贪心：每轮在所有可行连续段中取最长者（并列取最早开始，且尽量贴合
    ``prefer_from`` 以延续已有灌水段），直至选满或无段可选。
    """
    frozen = frozen_minutes or set()
    if need <= 0:
        return []

    feasible = [
        m
        for m in range(window_start, window_end + 1)
        if m not in frozen and occupied.get(m, 0.0) + flow <= pump_limit
    ]
    if not feasible:
        return []

    chosen: List[int] = []
    chosen_set = set()
    remaining = need
    while remaining > 0:
        # 枚举所有连续可行段（排除已选分钟）。
        runs: List[List[int]] = []
        cur: List[int] = []
        for m in feasible:
            if m in chosen_set:
                continue
            if cur and m != cur[-1] + 1:
                runs.append(cur)
                cur = []
            cur.append(m)
        if cur:
            runs.append(cur)
        if not runs:
            break

        def rank(run: List[int]):
            # 段越长越好；等长时优先包含/贴近 prefer_from，再取最早。
            proximity = 0
            if prefer_from is not None:
                if run[0] <= prefer_from <= run[-1]:
                    proximity = 0
                else:
                    proximity = min(abs(run[0] - prefer_from), abs(run[-1] - prefer_from))
            return (-min(len(run), remaining), proximity, run[0])

        best = min(runs, key=rank)
        take = min(len(best), remaining)
        picked = best[:take]
        chosen.extend(picked)
        chosen_set.update(picked)
        remaining -= take

    chosen.sort()
    return chosen


def plan_all(zones: List[dict], pump_limit: float,
             pre_occupied: Optional[Dict[int, float]] = None,
             frozen_minutes: Optional[set] = None) -> dict:
    """生成全量（或故障后剩余部分）的灌溉计划。

    参数
    ----
    zones: 每个分区为 dict，字段：
        id, name, target(目标水量 L), flow(每分钟流量 L/min),
        window_start, window_end（分钟序号）, priority（小者优先）,
        remaining（尚需水量 L）, status（active/faulted/done）,
        last_delivered_minute（已结算的最后一分钟，用于少启停延续）。
    pump_limit: 水泵每分钟供水上限（L/min）。
    pre_occupied: {minute: 已占用流量}，表示这些分钟的供水能力已被
        已结算的历史计划占用，重排时只能使用剩余能力（已结算分钟不可重算）。
    frozen_minutes: 已结算分钟集合，重排时整体冻结、不得再安排新阀门。

    返回
    ----
    dict:
        plan: {minute: [ {zone_id, amount, flow}, ... ]}
        per_zone: {zone_id: {scheduled_minutes:[...], planned_amount,
                             remaining_after, feasible, reason}}
        zone_order: 处理顺序的分区 id 列表
        occupied: 每分钟已分配流量（调试/展示用）
    """
    occupied: Dict[int, float] = dict(pre_occupied or {})
    plan: Dict[int, List[dict]] = {}
    per_zone: Dict[int, dict] = {}
    zone_order: List[int] = []

    ordered = sorted(
        zones,
        key=lambda z: (
            z["priority"],
            z["id"],
        ),
    )

    for z in ordered:
        zid = z["id"]
        zone_order.append(zid)
        flow = float(z["flow"])
        remaining = float(z["remaining"])
        entry = {
            "scheduled_minutes": [],
            "planned_amount": 0.0,
            "remaining_after": remaining,
            "feasible": True,
            "reason": "",
        }
        per_zone[zid] = entry

        if z.get("status") == "done" or remaining <= 0:
            entry["feasible"] = True
            entry["reason"] = "已完成"
            entry["remaining_after"] = 0.0
            continue
        if z.get("status") == "faulted":
            entry["feasible"] = False
            entry["reason"] = "阀门故障，已停止参与排程"
            continue
        if flow > pump_limit:
            entry["feasible"] = False
            entry["reason"] = (
                f"分区流量 {flow:g} L/min 超过水泵上限 {pump_limit:g} L/min，任何分钟都无法开启"
            )
            continue

        # 需要的分钟数 = 向上取整(剩余水量 / 每分钟流量)，最后一分钟按残量结算。
        need_minutes = int((remaining + flow - 1e-9) // flow)
        need_minutes = max(1, need_minutes)

        window_len = z["window_end"] - z["window_start"] + 1
        window_too_short = False
        if window_len < need_minutes:
            entry["feasible"] = False
            entry["reason"] = (
                f"时间窗仅 {window_len} 分钟，按 {flow:g} L/min 至少需要 {need_minutes} 分钟，窗口不足"
            )
            window_too_short = True

        prefer_from = z.get("last_delivered_minute")
        if prefer_from is not None:
            prefer_from += 1
        minutes = _choose_minutes(
            need_minutes,
            z["window_start"],
            z["window_end"],
            occupied,
            flow,
            pump_limit,
            prefer_from,
            frozen_minutes=frozen_minutes,
        )

        if len(minutes) < need_minutes and not window_too_short:
            entry["feasible"] = False
            if not minutes:
                entry["reason"] = (
                    f"窗口内没有任何分钟可在不超过水泵上限的前提下开启（窗口 "
                    f"{z['window_start']}-{z['window_end']} 分钟供水能力已被高优先级分区占满）"
                )
            else:
                entry["reason"] = (
                    f"窗口内仅有 {len(minutes)} 个可行分钟，需要 {need_minutes} 分钟；"
                    "其余分钟受水泵供水上限或高优先级分区占用限制，无法完成"
                )

        # 最后一分钟按剩余水量结算，避免超灌。
        left = remaining
        for m in minutes:
            amount = min(flow, left)
            plan.setdefault(m, []).append(
                {"zone_id": zid, "amount": round(amount, 6), "flow": flow}
            )
            occupied[m] = occupied.get(m, 0.0) + flow
            left -= amount
            if left <= 1e-9:
                left = 0.0

        entry["scheduled_minutes"] = minutes
        entry["planned_amount"] = round(remaining - left, 6)
        entry["remaining_after"] = round(left, 6)

    return {
        "plan": plan,
        "per_zone": per_zone,
        "zone_order": zone_order,
        "occupied": occupied,
    }
