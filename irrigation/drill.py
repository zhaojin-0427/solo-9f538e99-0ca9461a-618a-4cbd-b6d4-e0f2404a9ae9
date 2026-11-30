"""管网检修演练核心（纯函数、仅依赖标准库，便于单元测试）。

场景
====
园丁要拆检一个漏水接头（joint），但旁边的苗床仍得供水。本模块在一张
无向管网上做双向连通判断，回答两个问题：

1. 按现场登记的阀位，当前是否满足“可拆检”的全部安全条件；
2. 若不满足，给出**改动阀数最少**的合格阀位建议（卡住的阀保持不动）。

模型
====
* 节点（node）：管网中的连接点，水泵、待拆接头、分区取水点都是节点。
* 管段（segment/edge）：连接两个节点的无向边，至多 24 段；其中至多
  12 段带阀。无阀管段永远连通；带阀管段只在阀门打开（open=1）时连通。
* 阀门状态：open=1 打开 / open=0 关闭；stuck=1 表示阀卡住，阀位被
  固定在当前登记值，任何建议都不允许改动它。

可拆检条件（三者同时成立）
==========================
1. 每个“须保供”分区绑定的节点都能双向连通到水泵节点；
2. 待拆接头与水泵隔绝（不存在连通路径）；
3. 单阀失效安全：把**任意一只当前关闭的阀**意外打开后，接头仍与
   水泵隔绝。

连通/最短关闭阀路径
====================
把关闭的带阀管段视为代价 1、其余可通行管段代价 0，用 0-1 BFS 求
两节点间的最小代价路径（即“任意一条通路最少要经过几道关闭阀”）：

* 代价为 0 即存在完全打开的连通路径（供水判断）；
* 不可达即彻底隔绝；
* 最短代价 >= 2 即每条泵→接头通路都至少隔着两道关闭阀，任意一只
  关闭阀单独打开（失效）后，该通路上仍至少剩一道关闭阀 → 接头依然
  隔绝。这正是单阀失效安全条件的等价表述（代码中另做逐阀字面复核，
  并顺带收集“关键阀”：单独打开它就会让接头通泵的阀）。
"""

from __future__ import annotations

from collections import deque
from typing import Dict, List, Optional, Sequence, Tuple

MAX_SEGMENTS = 24
MAX_VALVED_SEGMENTS = 12

# 0-1 BFS 中表示“不可达”的代价上界（实际代价不可能超过阀门总数 12）。
INF = 10 ** 6


class DrillValidationError(ValueError):
    """演练录入数据不合法。"""


# --------------------------------------------------------------------------- #
# 图构建与基础连通
# --------------------------------------------------------------------------- #

def build_adjacency(
    segments: Sequence[dict],
    valve_states: Optional[Dict[int, int]] = None,
) -> Dict[str, List[Tuple[str, int, int]]]:
    """根据管段列表构建无向邻接表。

    segments: 每项含 id, node_a, node_b, has_valve(0/1)。
    valve_states: {segment_id: 1 打开 / 0 关闭}；缺省视为全开。

    返回 {node: [(neighbor, segment_id, cost), ...]}，
    cost 仅取 0（可通行）或 1（带阀且当前关闭）。
    注意：关闭的阀仍是图的一条边，只是通行代价为 1，这样 0-1 BFS
    才能回答“打开几只阀可以连通”。
    """
    valve_states = valve_states or {}
    adj: Dict[str, List[Tuple[str, int, int]]] = {}
    for seg in segments:
        a = seg["node_a"]
        b = seg["node_b"]
        adj.setdefault(a, [])
        adj.setdefault(b, [])
        if seg.get("has_valve"):
            cost = 0 if valve_states.get(seg["id"], 1) == 1 else 1
        else:
            cost = 0
        adj[a].append((b, seg["id"], cost))
        adj[b].append((a, seg["id"], cost))
    return adj


def min_valve_cost(
    adj: Dict[str, List[Tuple[str, int, int]]],
    source: str,
    target: str,
) -> int:
    """0-1 BFS：source 到 target 的最小“关闭阀”代价；不可达返回 INF。

    代价 0 表示当前阀位下直接连通；代价 k 表示沿最优路径还需打开 k
    只关闭的阀才能连通。
    """
    if source not in adj or target not in adj:
        return INF
    if source == target:
        return 0
    dist = {source: 0}
    dq: deque[str] = deque([source])
    while dq:
        node = dq.popleft()
        cur = dist[node]
        if node == target:
            return cur
        for nxt, _seg_id, cost in adj[node]:
            nd = cur + cost
            if nd < dist.get(nxt, INF):
                dist[nxt] = nd
                if cost == 0:
                    dq.appendleft(nxt)
                else:
                    dq.append(nxt)
    return INF


def connected(
    adj: Dict[str, List[Tuple[str, int, int]]],
    source: str,
    target: str,
) -> bool:
    """当前阀位下两节点是否双向连通（无向图，双向等价）。"""
    return min_valve_cost(adj, source, target) == 0


def _reachable_zero_cost(
    adj: Dict[str, List[Tuple[str, int, int]]], source: str
) -> set:
    """只走代价 0 的边（打开的阀/无阀管段），返回可达节点集合。"""
    if source not in adj:
        return set()
    seen = {source}
    stack = [source]
    while stack:
        node = stack.pop()
        for nxt, _seg_id, cost in adj[node]:
            if cost == 0 and nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #

def validate_drill_setup(
    pump_node: str,
    joint_node: str,
    segments: Sequence[dict],
    zone_bindings: Sequence[dict],
) -> None:
    """校验演练录入；不合法抛 DrillValidationError。"""
    pump_node = (pump_node or "").strip()
    joint_node = (joint_node or "").strip()
    if not pump_node:
        raise DrillValidationError("请录入水泵所在节点")
    if not joint_node:
        raise DrillValidationError("请录入待拆接头所在节点")
    if pump_node == joint_node:
        raise DrillValidationError("水泵节点与待拆接头节点不能是同一个节点，否则无法隔绝")

    if len(segments) > MAX_SEGMENTS:
        raise DrillValidationError(f"管段最多 {MAX_SEGMENTS} 段")
    valved = [s for s in segments if s.get("has_valve")]
    if len(valved) > MAX_VALVED_SEGMENTS:
        raise DrillValidationError(f"带阀管段最多 {MAX_VALVED_SEGMENTS} 段")
    if not segments:
        raise DrillValidationError("至少录入 1 段管段")

    seen_ids = set()
    node_names = set()
    for idx, seg in enumerate(segments, start=1):
        a = (seg.get("node_a") or "").strip()
        b = (seg.get("node_b") or "").strip()
        if not a or not b:
            raise DrillValidationError(f"第 {idx} 段管段两端节点都必须填写")
        if a == b:
            raise DrillValidationError(f"第 {idx} 段管段两端不能是同一节点（{a}）")
        if seg["id"] in seen_ids:
            raise DrillValidationError(f"管段编号重复：{seg['id']}")
        seen_ids.add(seg["id"])
        node_names.add(a)
        node_names.add(b)

    for name, label in ((pump_node, "水泵节点"), (joint_node, "待拆接头节点")):
        if name not in node_names:
            raise DrillValidationError(f"{label} {name} 未出现在任何管段两端")

    for zb in zone_bindings:
        if not zb.get("must_supply"):
            continue
        bound = (zb.get("node") or "").strip()
        if not bound:
            raise DrillValidationError(
                f"分区 {zb.get('zone_name', zb['zone_id'])} 勾选了须保供，但未绑定管网节点"
            )
        if bound not in node_names:
            raise DrillValidationError(
                f"分区 {zb.get('zone_name', zb['zone_id'])} 绑定的节点 {bound} 不在管网中"
            )


# --------------------------------------------------------------------------- #
# 评估
# --------------------------------------------------------------------------- #

def evaluate(
    segments: Sequence[dict],
    valve_states: Dict[int, int],
    pump_node: str,
    joint_node: str,
    zone_bindings: Sequence[dict],
) -> dict:
    """按给定阀位核对可拆检条件，返回结构化结论（不做任何修改）。

    返回字段
    --------
    feasible: 三项条件是否全部满足
    supply_ok / isolation_ok / single_failure_ok: 分项结论
    unreachable_zones: 供水中断的须保供分区 [{zone_id, zone_name, node}]
    joint_reachable: 接头当前是否与泵连通
    min_closed_valve_path: 泵到接头任意通路最少经过的关闭阀数（不可达为 INF）
    critical_valves: 单阀失效会让接头重新连通的关闭阀（管段 id 列表）
    reachable_nodes: 当前阀位下泵可达的全部节点（页面高亮用）
    """
    adj = build_adjacency(segments, valve_states)

    must = [zb for zb in zone_bindings if zb.get("must_supply") and zb.get("node")]
    unreachable: List[dict] = []
    for zb in must:
        if not connected(adj, pump_node, zb["node"].strip()):
            unreachable.append(
                {
                    "zone_id": zb["zone_id"],
                    "zone_name": zb.get("zone_name", str(zb["zone_id"])),
                    "node": zb["node"].strip(),
                }
            )

    joint_cost = min_valve_cost(adj, pump_node, joint_node)
    joint_reachable = joint_cost == 0
    # 最短“关闭阀”路径：任意一条泵→接头通路最少要经过的关闭阀数；
    # >=2 即每条通路都隔着至少两道关闭阀（单阀失效后仍隔绝）。
    min_closed_valve_path = INF if joint_cost >= INF else joint_cost

    # 字面复核单阀失效：逐只打开当前关闭的阀，检查接头是否仍隔绝。
    # 同时收集“关键阀”——一旦它单独失效（打开）接头就通泵的阀。
    critical: List[int] = []
    single_failure_ok = True
    if not joint_reachable:
        for seg in segments:
            if not seg.get("has_valve"):
                continue
            if valve_states.get(seg["id"], 1) != 0:
                continue
            trial = dict(valve_states)
            trial[seg["id"]] = 1
            adj2 = build_adjacency(segments, trial)
            if connected(adj2, pump_node, joint_node):
                single_failure_ok = False
                critical.append(seg["id"])
    else:
        # 接头已经通泵，单阀失效条件自然不成立。
        single_failure_ok = False

    return {
        "feasible": (
            not unreachable and not joint_reachable and single_failure_ok
        ),
        "supply_ok": not unreachable,
        "isolation_ok": not joint_reachable,
        "single_failure_ok": single_failure_ok,
        "unreachable_zones": unreachable,
        "joint_reachable": joint_reachable,
        "min_closed_valve_path": min_closed_valve_path,
        "critical_valves": critical,
        "reachable_nodes": sorted(_reachable_zero_cost(adj, pump_node)),
    }


# --------------------------------------------------------------------------- #
# 最少改阀建议（枚举 + 0-1 BFS；阀门 <= 12，2^12 可承受）
# --------------------------------------------------------------------------- #

def recommend(
    segments: Sequence[dict],
    valve_states: Dict[int, int],
    stuck_flags: Dict[int, int],
    pump_node: str,
    joint_node: str,
    zone_bindings: Sequence[dict],
) -> dict:
    """求改动阀数最少的合格阀位；卡住的阀固定不动。

    返回
    ----
    solvable: 是否存在合格阀位
    changes: 最少改动阀数（无解为 None）
    suggested_states: {seg_id: 0/1} 完整阀位（含未改动阀；无解为 None）
    changed_segments: 需要扳动的管段 id 列表（无解为 []）
    reasons: 无解时的原因列表（有解为空，诊断逻辑见 _diagnose_no_solution）
    """
    valved = [s for s in segments if s.get("has_valve")]
    movable = [s for s in valved if not stuck_flags.get(s["id"])]

    def states_of(mask: int) -> Dict[int, int]:
        states: Dict[int, int] = {}
        for i, seg in enumerate(movable):
            states[seg["id"]] = 1 if (mask >> i) & 1 else 0
        for seg in valved:
            if seg["id"] not in states:  # 卡住的阀：固定在登记阀位
                states[seg["id"]] = valve_states.get(seg["id"], 1)
        return states

    n = len(movable)
    candidates: List[Tuple[int, int, Dict[int, int]]] = []
    for mask in range(1 << n):
        states = states_of(mask)
        result = evaluate(
            segments, states, pump_node, joint_node, zone_bindings
        )
        if result["feasible"]:
            changes = sum(
                1 for seg in movable
                if states[seg["id"]] != valve_states.get(seg["id"], 1)
            )
            # 次序键：改动数优先；并列时阀位元组按管段 id 字典序，
            # 且偏打开（1 < 0 的逆序由 tuple 自身保证稳定可复现）。
            order_key = tuple(states[s["id"]] for s in valved)
            candidates.append((changes, order_key, states))  # type: ignore[arg-type]

    if not candidates:
        return {
            "solvable": False,
            "changes": None,
            "suggested_states": None,
            "changed_segments": [],
            "reasons": _diagnose_no_solution(
                segments, valve_states, stuck_flags,
                pump_node, joint_node, zone_bindings,
            ),
        }

    candidates.sort(key=lambda item: (item[0], item[1]))
    changes, _order_key, best_states = candidates[0]
    changed_segments = [
        seg["id"] for seg in movable
        if best_states[seg["id"]] != valve_states.get(seg["id"], 1)
    ]
    return {
        "solvable": True,
        "changes": changes,
        "suggested_states": best_states,
        "changed_segments": changed_segments,
        "reasons": [],
    }


def _diagnose_no_solution(
    segments: Sequence[dict],
    valve_states: Dict[int, int],
    stuck_flags: Dict[int, int],
    pump_node: str,
    joint_node: str,
    zone_bindings: Sequence[dict],
) -> List[str]:
    """无解时拆解原因：分别放松约束，定位是供水、隔绝还是单阀失效做不到。"""
    reasons: List[str] = []
    valved = [s for s in segments if s.get("has_valve")]
    movable = [s for s in valved if not stuck_flags.get(s["id"])]
    n = len(movable)

    def states_of(mask: int) -> Dict[int, int]:
        states = {}
        for i, seg in enumerate(movable):
            states[seg["id"]] = 1 if (mask >> i) & 1 else 0
        for seg in valved:
            states.setdefault(seg["id"], valve_states.get(seg["id"], 1))
        return states

    must = [zb for zb in zone_bindings if zb.get("must_supply") and zb.get("node")]

    best_supply = None
    best_isolation = None
    best_two = None
    for mask in range(1 << n):
        states = states_of(mask)
        adj = build_adjacency(segments, states)
        supply_fail = [
            zb for zb in must
            if not connected(adj, pump_node, zb["node"].strip())
        ]
        cost = min_valve_cost(adj, pump_node, joint_node)
        if not supply_fail and best_supply is None:
            best_supply = (mask, states, [z["zone_name"] for z in supply_fail])
        if cost >= 1 and best_isolation is None:
            best_isolation = (mask, states, cost)
        if cost >= 2 and best_two is None:
            best_two = (mask, states, cost)
        if best_supply and best_isolation and best_two:
            break

    # 1) 供水侧：即使所有可动阀全开，仍有须保供分区到不了泵。
    all_open = states_of((1 << n) - 1)
    adj_open = build_adjacency(segments, all_open)
    permanently_unreachable = [
        zb for zb in must
        if not connected(adj_open, pump_node, zb["node"].strip())
    ]
    if permanently_unreachable:
        names = "、".join(
            f"{zb.get('zone_name', zb['zone_id'])}（节点 {zb['node'].strip()}）"
            for zb in permanently_unreachable
        )
        reasons.append(
            f"管网拓扑上须保供分区 {names} 与水泵之间没有连通路径，"
            "任何阀位都无法保供（需先增补管段或调整绑定节点）"
        )
    elif best_supply is None:
        reasons.append("供水与隔绝要求相互冲突：保供所需的通路同时会把水泵连到待拆接头")

    # 2) 隔绝侧：所有可动阀全关后接头仍通泵，只能靠卡住的阀/拓扑本身。
    all_closed = states_of(0)
    adj_closed = build_adjacency(segments, all_closed)
    if connected(adj_closed, pump_node, joint_node):
        stuck_open = [
            seg["id"] for seg in valved
            if stuck_flags.get(seg["id"]) and valve_states.get(seg["id"], 1) == 1
        ]
        if stuck_open:
            reasons.append(
                f"水泵到接头之间存在不经过任何可关闭阀门的通路，"
                f"且卡住的阀（管段 {', '.join(map(str, stuck_open))}）处于打开状态，"
                "无法隔绝接头"
            )
        else:
            reasons.append(
                "水泵到接头之间存在不含阀门的连通路径（无阀管段直连），无法靠关阀隔绝"
            )
    elif best_isolation is None:
        reasons.append("能让接头隔绝的阀位都会切断至少一个须保供分区，供隔冲突无解")

    # 3) 单阀失效侧：能隔绝但凑不出两道独立关闭阀（最小割 < 2）。
    if (
        not permanently_unreachable
        and best_isolation is not None
        and best_two is None
    ):
        stuck_closed = [
            seg["id"] for seg in valved
            if stuck_flags.get(seg["id"]) and valve_states.get(seg["id"], 1) == 0
        ]
        if len(movable) == 0 and stuck_closed:
            reasons.append(
                "泵到接头之间只有一道关闭阀可依赖，且所有阀均已卡住，"
                "无法形成单阀失效后的第二道隔绝"
            )
        else:
            reasons.append(
                "泵到接头之间最多只能布置一道关闭阀（管段拓扑缺少第二条带阀支路），"
                "单阀失效安全条件无法满足"
            )

    if not reasons:  # 兜底：枚举已确认无解，却未能归类时给出通用说明。
        reasons.append(
            "在现有管网拓扑与卡阀约束下，不存在同时满足保供、隔绝与单阀失效安全的阀位"
        )
    return reasons
