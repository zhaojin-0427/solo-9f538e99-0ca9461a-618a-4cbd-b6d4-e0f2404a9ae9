"""SQLite 持久化 + 按分钟推进的灌溉引擎。

关键不变量
==========
* minute_logs 中已结算的分钟（settled=1）永不重算；重排只作用于
  “当前分钟之后”的计划。
* 故障分钟按实际流量结算后，分区 remaining 只扣减实灌量，未完成水量
  不会重复计入（重排基于扣减后的 remaining）。
* 重排会整体删除尚未结算的 plan_entries 后重建，已结算的历史计划保留。
"""

from __future__ import annotations

import os
import sqlite3
from typing import List, Optional

from scheduler import plan_all
from drill import (
    DrillValidationError,
    evaluate,
    recommend,
    validate_drill_setup,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pump_limit REAL NOT NULL,
    horizon_end INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS zones (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    target REAL NOT NULL,
    flow REAL NOT NULL,
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    remaining REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    last_delivered_minute INTEGER
);
CREATE TABLE IF NOT EXISTS state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_minute INTEGER NOT NULL DEFAULT 0,
    in_progress INTEGER NOT NULL DEFAULT 0,
    running INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS minute_logs (
    minute INTEGER NOT NULL,
    zone_id INTEGER NOT NULL,
    planned_amount REAL NOT NULL,
    actual_amount REAL NOT NULL,
    flow REAL NOT NULL,
    faulted INTEGER NOT NULL DEFAULT 0,
    settled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, zone_id)
);
CREATE TABLE IF NOT EXISTS plan_entries (
    minute INTEGER NOT NULL,
    zone_id INTEGER NOT NULL,
    amount REAL NOT NULL,
    flow REAL NOT NULL,
    settled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, zone_id)
);
CREATE TABLE IF NOT EXISTS zone_plan_info (
    zone_id INTEGER PRIMARY KEY,
    feasible INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    planned_amount REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    minute INTEGER NOT NULL,
    zone_id INTEGER,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- 检修演练：一次演练一份配置（id 固定 1），随清空灌溉轮次一并清除。
CREATE TABLE IF NOT EXISTS drill_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pump_node TEXT NOT NULL,
    joint_node TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS drill_segments (
    id INTEGER PRIMARY KEY,
    node_a TEXT NOT NULL,
    node_b TEXT NOT NULL,
    has_valve INTEGER NOT NULL DEFAULT 0,
    seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS drill_valve_states (
    segment_id INTEGER PRIMARY KEY,
    is_open INTEGER NOT NULL DEFAULT 1,
    stuck INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (segment_id) REFERENCES drill_segments(id)
);
CREATE TABLE IF NOT EXISTS drill_zone_bindings (
    zone_id INTEGER PRIMARY KEY,
    node TEXT NOT NULL DEFAULT '',
    must_supply INTEGER NOT NULL DEFAULT 0
);
"""


def get_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # timeout：多线程并发写时等待 SQLite 写锁，而不是立即抛错。
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
    row = conn.execute("SELECT id FROM state WHERE id = 1").fetchone()
    if row is None:
        conn.execute("INSERT INTO state (id) VALUES (1)")
        conn.commit()


# --------------------------------------------------------------------------- #
# 配置录入
# --------------------------------------------------------------------------- #

def save_configuration(
    conn: sqlite3.Connection,
    pump_limit: float,
    horizon_end: int,
    zones: List[dict],
) -> None:
    """全新录入配置（会清空所有历史数据）。zones 为 1..6 个有效分区。"""
    conn.executescript(
        """
        DELETE FROM events;
        DELETE FROM zone_plan_info;
        DELETE FROM plan_entries;
        DELETE FROM minute_logs;
        DELETE FROM zones;
        DELETE FROM config;
        DELETE FROM drill_zone_bindings;
        DELETE FROM drill_valve_states;
        DELETE FROM drill_segments;
        DELETE FROM drill_config;
        UPDATE state SET current_minute = 0, in_progress = 0,
                         running = 1, finished = 0, note = '';
        """
    )
    conn.execute(
        "INSERT INTO config (id, pump_limit, horizon_end) VALUES (1, ?, ?)",
        (pump_limit, horizon_end),
    )
    for idx, z in enumerate(zones, start=1):
        conn.execute(
            """
            INSERT INTO zones (id, name, target, flow, window_start,
                               window_end, priority, remaining, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                idx,
                z["name"],
                z["target"],
                z["flow"],
                z["window_start"],
                z["window_end"],
                z["priority"],
                z["target"],
            ),
        )
    conn.execute(
        "INSERT INTO events (minute, zone_id, kind, message) VALUES (0, NULL, ?, ?)",
        ("info", f"配置已录入：{len(zones)} 个分区，水泵上限 {pump_limit:g} L/min"),
    )
    conn.commit()
    replan(conn)


# --------------------------------------------------------------------------- #
# 排程 / 重排
# --------------------------------------------------------------------------- #

def _load_zone_dicts(conn: sqlite3.Connection) -> List[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM zones ORDER BY id")]


def replan(conn: sqlite3.Connection) -> dict:
    """基于当前 remaining/状态，对未结算分钟重新生成计划（不触碰历史）。"""
    cfg = conn.execute("SELECT * FROM config WHERE id = 1").fetchone()
    if cfg is None:
        return {}
    state = conn.execute("SELECT * FROM state WHERE id = 1").fetchone()
    zones = _load_zone_dicts(conn)
    # 已结算分钟的供水能力视为已占用；按“实际流量”计，故障分钟少用的
    # 能力仍可被其余分区利用（已结算分钟本身不可重算）。
    pre_occupied = {}
    frozen = set()
    for r in conn.execute(
        "SELECT minute, SUM(actual_amount) AS used FROM minute_logs GROUP BY minute"
    ):
        pre_occupied[r["minute"]] = r["used"]
        frozen.add(r["minute"])
    result = plan_all(
        zones,
        cfg["pump_limit"],
        pre_occupied=pre_occupied,
        frozen_minutes=frozen,
    )

    # 仅删除尚未结算的计划条目；已结算历史原样保留。
    conn.execute("DELETE FROM plan_entries WHERE settled = 0")
    conn.execute("DELETE FROM zone_plan_info")
    current_minute = state["current_minute"]
    # 重排只作用于“当前分钟及之后”；已结算分钟不可重算。
    plan = {m: entries for m, entries in result["plan"].items() if m >= current_minute}
    for minute, entries in plan.items():
        for e in entries:
            conn.execute(
                "INSERT INTO plan_entries (minute, zone_id, amount, flow, settled)"
                " VALUES (?, ?, ?, ?, 0)",
                (minute, e["zone_id"], e["amount"], e["flow"]),
            )
    for z in zones:
        info = result["per_zone"][z["id"]]
        conn.execute(
            "INSERT INTO zone_plan_info (zone_id, feasible, reason, planned_amount)"
            " VALUES (?, ?, ?, ?)",
            (
                z["id"],
                1 if info["feasible"] else 0,
                info["reason"],
                info["planned_amount"],
            ),
        )

    # 终态判定：无活动剩余分区，或时钟已越过全部窗口终点。
    active = [z for z in zones if z["status"] == "active" and z["remaining"] > 1e-9]
    beyond_horizon = state["current_minute"] > cfg["horizon_end"]
    future_entries = conn.execute(
        "SELECT COUNT(*) AS c FROM plan_entries WHERE minute >= ?",
        (state["current_minute"],),
    ).fetchone()["c"]
    if not active or beyond_horizon:
        conn.execute(
            "UPDATE state SET finished = 1, in_progress = 0 WHERE id = 1"
        )
        unfinished = [
            z for z in zones
            if z["remaining"] > 1e-9 and z["status"] != "done"
        ]
        if not unfinished:
            note = "所有可灌工作已完成。"
        else:
            parts = []
            for z in unfinished:
                info = result["per_zone"][z["id"]]
                parts.append(
                    f"{z['name']}（剩 {z['remaining']:g}L）："
                    f"{info['reason'] or '阀门故障或窗口/供水能力不足，无法完成'}"
                )
            prefix = (
                "时钟已越过全部灌溉窗口" if beyond_horizon else "无可安排的剩余灌水"
            )
            note = prefix + "，运行结束。未完成原因——" + "；".join(parts)
        conn.execute(
            "UPDATE state SET note = ? WHERE id = 1", (note,)
        )
        conn.execute(
            "INSERT INTO events (minute, zone_id, kind, message) VALUES (?, NULL, ?, ?)",
            (state["current_minute"], "end", note),
        )
    elif future_entries == 0:
        # 暂无可安排分钟但窗口未尽：保持运行，等待空闲分钟空转后再重排。
        conn.execute(
            "UPDATE state SET note = '' WHERE id = 1"
        )
    conn.commit()
    return result


# --------------------------------------------------------------------------- #
# 按分钟推进
# --------------------------------------------------------------------------- #

def advance(conn: sqlite3.Connection, faults: Optional[dict] = None) -> dict:
    """推进一个分钟。

    faults: {zone_id: 实际灌水量(L)}，仅对当前分钟计划开启的分区有效；
            缺省/None 表示全部按计划正常结算。

    结算规则：当前分钟按实际流量（正常=计划流量；故障=传入实灌量）写入
    minute_logs 并置 settled=1；随后故障分区置 faulted，对“之后的分钟”重排。
    """
    faults = faults or {}
    state = conn.execute("SELECT * FROM state WHERE id = 1").fetchone()
    if state is None or not state["running"] or state["finished"]:
        return {"ok": False, "error": "运行已结束，请重新录入配置"}
    if state["in_progress"]:
        return {"ok": False, "error": "当前分钟尚未结算"}

    minute = state["current_minute"]
    entries = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM plan_entries WHERE minute = ? ORDER BY zone_id", (minute,)
        )
    ]

    conn.execute("UPDATE state SET in_progress = 1 WHERE id = 1")

    if not entries:
        # 空闲分钟：照常推进，不留日志。
        conn.execute(
            "INSERT INTO events (minute, zone_id, kind, message) VALUES (?, NULL, ?, ?)",
            (minute, "idle", f"第 {minute} 分钟无阀门开启，时钟空转"),
        )
    else:
        for e in entries:
            zid = e["zone_id"]
            actual = e["amount"]
            faulted = 0
            if zid in faults:
                actual = float(faults[zid])
                if actual < 0 or actual > e["flow"] + 1e-9:
                    conn.rollback()
                    return {
                        "ok": False,
                        "error": (
                            f"分区 {zid} 的实灌量需在 0 到 {e['flow']:g} L 之间"
                        ),
                    }
                faulted = 1
            actual = round(min(actual, e["amount"]) if not faulted else actual, 6)
            # 故障实灌可能高于计划残量（残量本就 <= flow），以不超过该分钟
            # 阀门额定流量为上限；remaining 扣减以实际为准且不扣成负数。
            conn.execute(
                """
                INSERT INTO minute_logs (minute, zone_id, planned_amount,
                                         actual_amount, flow, faulted, settled)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    minute,
                    zid,
                    e["amount"],
                    actual,
                    e["flow"],
                    faulted,
                ),
            )
            conn.execute(
                "UPDATE plan_entries SET settled = 1 WHERE minute = ? AND zone_id = ?",
                (minute, zid),
            )
            zone = conn.execute(
                "SELECT * FROM zones WHERE id = ?", (zid,)
            ).fetchone()
            new_remaining = round(max(0.0, zone["remaining"] - actual), 6)
            if new_remaining <= 1e-9:
                new_status = "done" if not faulted else zone["status"]
            else:
                new_status = zone["status"]
            conn.execute(
                "UPDATE zones SET remaining = ?, status = ?, "
                "last_delivered_minute = ? WHERE id = ?",
                (new_remaining, new_status, minute, zid),
            )
            if faulted:
                conn.execute(
                    "UPDATE zones SET status = 'faulted' WHERE id = ?", (zid,)
                )
                conn.execute(
                    "INSERT INTO events (minute, zone_id, kind, message)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        minute,
                        zid,
                        "fault",
                        f"第 {minute} 分钟阀门故障，计划 {e['amount']:g}L，"
                        f"按实际 {actual:g}L 结算；已结算分钟不重算，剩余水量重新排程",
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO events (minute, zone_id, kind, message)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        minute,
                        zid,
                        "tick",
                        f"第 {minute} 分钟正常结算 {actual:g}L",
                    ),
                )

    conn.execute(
        "UPDATE state SET current_minute = current_minute + 1, in_progress = 0"
        " WHERE id = 1"
    )
    conn.commit()

    # 已结算分钟不可重算：重排只影响之后的计划。
    replan(conn)
    return {"ok": True, "minute": minute}


def reset(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DELETE FROM events;
        DELETE FROM zone_plan_info;
        DELETE FROM plan_entries;
        DELETE FROM minute_logs;
        DELETE FROM zones;
        DELETE FROM config;
        DELETE FROM drill_zone_bindings;
        DELETE FROM drill_valve_states;
        DELETE FROM drill_segments;
        DELETE FROM drill_config;
        UPDATE state SET current_minute = 0, in_progress = 0,
                         running = 0, finished = 0, note = '';
        """
    )
    conn.commit()


# --------------------------------------------------------------------------- #
# 检修演练持久化
# --------------------------------------------------------------------------- #

def _load_drill_rows(conn: sqlite3.Connection) -> dict:
    """读取演练全部原始行（无演练时各字段为空）。"""
    cfg_row = conn.execute("SELECT * FROM drill_config WHERE id = 1").fetchone()
    segments = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM drill_segments ORDER BY seq, id"
        )
    ]
    valve_rows = {
        r["segment_id"]: dict(r)
        for r in conn.execute("SELECT * FROM drill_valve_states")
    }
    for seg in segments:
        vr = valve_rows.get(seg["id"])
        seg["is_open"] = vr["is_open"] if vr else 1
        seg["stuck"] = vr["stuck"] if vr else 0
    bindings = {
        r["zone_id"]: dict(r)
        for r in conn.execute("SELECT * FROM drill_zone_bindings")
    }
    return {
        "config": dict(cfg_row) if cfg_row else None,
        "segments": segments,
        "bindings": bindings,
    }


def _drill_view(conn: sqlite3.Connection, zones: List[dict]) -> Optional[dict]:
    """组装演练视图：原始配置 + 按当前现场阀位核对的结论 + 最少改阀建议。"""
    rows = _load_drill_rows(conn)
    if rows["config"] is None:
        return None

    valve_states = {
        seg["id"]: seg["is_open"] for seg in rows["segments"] if seg["has_valve"]
    }
    stuck_flags = {
        seg["id"]: seg["stuck"] for seg in rows["segments"] if seg["has_valve"]
    }
    zone_bindings = []
    for z in zones:
        b = rows["bindings"].get(z["id"])
        zone_bindings.append(
            {
                "zone_id": z["id"],
                "zone_name": z["name"],
                "node": (b["node"] if b else "") or "",
                "must_supply": (b["must_supply"] if b else 0) or 0,
            }
        )

    cfg = rows["config"]
    result = evaluate(
        rows["segments"], valve_states,
        cfg["pump_node"], cfg["joint_node"], zone_bindings,
    )
    advice = recommend(
        rows["segments"], valve_states, stuck_flags,
        cfg["pump_node"], cfg["joint_node"], zone_bindings,
    )
    # 建议里标注每只阀相对现场阀位需要怎么动。
    suggested_actions = []
    if advice["solvable"]:
        for seg in rows["segments"]:
            if not seg["has_valve"]:
                continue
            target = advice["suggested_states"][seg["id"]]
            suggested_actions.append(
                {
                    "segment_id": seg["id"],
                    "from_open": seg["is_open"],
                    "to_open": target,
                    "stuck": seg["stuck"],
                    "changed": target != seg["is_open"],
                }
            )
    return {
        "config": cfg,
        "segments": rows["segments"],
        "zone_bindings": zone_bindings,
        "valve_count": len(valve_states),
        "evaluation": result,
        "advice": advice,
        "suggested_actions": suggested_actions,
    }


def save_drill_setup(
    conn: sqlite3.Connection,
    pump_node: str,
    joint_node: str,
    segments: List[dict],
    bindings: List[dict],
) -> None:
    """保存演练录入（泵/接头/管段/分区绑定），并做整体校验。

    重新保存会重建管段；沿用管段序号对应的旧阀位登记，新管段上的阀
    默认打开、未卡住。分区绑定整体覆盖。
    """
    # 先读旧阀位，便于重建后尽量保留园丁已登记的现场状态。
    old = _load_drill_rows(conn)
    old_valves = {
        seg["id"]: (seg["is_open"], seg["stuck"]) for seg in old["segments"]
    }
    validate_drill_setup(pump_node, joint_node, segments, bindings)

    conn.executescript(
        """
        DELETE FROM drill_zone_bindings;
        DELETE FROM drill_valve_states;
        DELETE FROM drill_segments;
        DELETE FROM drill_config;
        """
    )
    conn.execute(
        "INSERT INTO drill_config (id, pump_node, joint_node) VALUES (1, ?, ?)",
        (pump_node.strip(), joint_node.strip()),
    )
    for seq, seg in enumerate(segments):
        conn.execute(
            "INSERT INTO drill_segments (id, node_a, node_b, has_valve, seq)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                seg["id"], seg["node_a"].strip(), seg["node_b"].strip(),
                1 if seg["has_valve"] else 0, seq,
            ),
        )
        if seg["has_valve"]:
            prev = old_valves.get(seg["id"])
            is_open = prev[0] if prev is not None else 1
            stuck = prev[1] if prev is not None else 0
            conn.execute(
                "INSERT INTO drill_valve_states (segment_id, is_open, stuck)"
                " VALUES (?, ?, ?)",
                (seg["id"], is_open, stuck),
            )
    for b in bindings:
        conn.execute(
            "INSERT INTO drill_zone_bindings (zone_id, node, must_supply)"
            " VALUES (?, ?, ?)",
            (
                b["zone_id"], (b.get("node") or "").strip(),
                1 if b.get("must_supply") else 0,
            ),
        )
    conn.execute(
        "INSERT INTO events (minute, zone_id, kind, message) VALUES (0, NULL, ?, ?)",
        (
            "drill",
            f"检修演练配置已保存：泵节点 {pump_node.strip()}，待拆接头 "
            f"{joint_node.strip()}，管段 {len(segments)} 段（带阀 "
            f"{sum(1 for s in segments if s['has_valve'])} 段）",
        ),
    )
    conn.commit()


def register_valves(conn: sqlite3.Connection, registrations: List[dict]) -> None:
    """登记一批阀的现场实际状态。

    registrations: [{segment_id, is_open(0/1), stuck(0/1)}]。
    卡住的阀阀位不可更改；在同一次提交中解除卡住（stuck 1->0）时允许
    同时登记新阀位。未登记的阀保持原状。
    无解时由调用方依据视图展示原因，本函数只负责落库，已登记状态保留。
    """
    rows = _load_drill_rows(conn)
    if rows["config"] is None:
        raise DrillValidationError("请先保存检修演练配置，再登记阀门状态")
    known = {seg["id"]: seg for seg in rows["segments"] if seg["has_valve"]}

    # 先做整批校验：任一阀不合法则整体拒绝，保证已登记状态不被部分改写。
    normalized = []
    for reg in registrations:
        seg_id = reg["segment_id"]
        if seg_id not in known:
            raise DrillValidationError(f"管段 {seg_id} 上没有阀门，无法登记")
        seg = known[seg_id]
        is_open = 1 if reg["is_open"] else 0
        stuck = 1 if reg["stuck"] else 0
        if seg["stuck"] and stuck and is_open != seg["is_open"]:
            raise DrillValidationError(
                f"管段 {seg_id} 的阀卡在"
                f"{'打开' if seg['is_open'] else '关闭'}位，"
                "需先解除卡住才能改动阀位"
            )
        normalized.append((seg_id, is_open, stuck))

    # 整批通过后再落库（同一次提交解除卡住时允许一并登记新阀位）。
    for seg_id, is_open, stuck in normalized:
        conn.execute(
            "INSERT INTO drill_valve_states (segment_id, is_open, stuck)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(segment_id) DO UPDATE SET"
            " is_open = excluded.is_open, stuck = excluded.stuck",
            (seg_id, is_open, stuck),
        )
    conn.commit()


def apply_drill_advice(conn: sqlite3.Connection) -> dict:
    """把最少改阀建议套用到现场登记（卡住的阀不动），返回套用摘要。"""
    rows = _load_drill_rows(conn)
    if rows["config"] is None:
        raise DrillValidationError("请先保存检修演练配置")
    zones = _load_zone_dicts(conn)
    view = _drill_view(conn, zones)
    advice = view["advice"]
    if not advice["solvable"]:
        raise DrillValidationError("当前无合格阀位建议，无法套用")
    applied = []
    for action in view["suggested_actions"]:
        if action["stuck"] or not action["changed"]:
            continue
        conn.execute(
            "UPDATE drill_valve_states SET is_open = ? WHERE segment_id = ?",
            (action["to_open"], action["segment_id"]),
        )
        applied.append(action["segment_id"])
    conn.commit()
    return {"applied": applied, "changes": advice["changes"]}


# --------------------------------------------------------------------------- #
# 读取视图
# --------------------------------------------------------------------------- #

def get_dashboard(conn: sqlite3.Connection) -> dict:
    init_db(conn)
    state = dict(conn.execute("SELECT * FROM state WHERE id = 1").fetchone())
    cfg_row = conn.execute("SELECT * FROM config WHERE id = 1").fetchone()
    cfg = dict(cfg_row) if cfg_row else None
    zones = [dict(r) for r in conn.execute("SELECT * FROM zones ORDER BY id")]
    plan_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM plan_entries ORDER BY minute, zone_id"
        )
    ]
    log_rows = [
        dict(r) for r in conn.execute("SELECT * FROM minute_logs ORDER BY minute, zone_id")
    ]
    info_rows = {
        r["zone_id"]: dict(r)
        for r in conn.execute("SELECT * FROM zone_plan_info")
    }
    events = [
        dict(r)
        for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30")
    ]

    plan_by_minute = {}
    for r in plan_rows:
        plan_by_minute.setdefault(r["minute"], []).append(r)
    logs_by_minute = {}
    for r in log_rows:
        logs_by_minute.setdefault(r["minute"], []).append(r)

    actual_totals = {}
    for r in log_rows:
        actual_totals[r["zone_id"]] = actual_totals.get(r["zone_id"], 0.0) + r["actual_amount"]

    for z in zones:
        z["actual_total"] = round(actual_totals.get(z["id"], 0.0), 6)
        info = info_rows.get(z["id"])
        z["plan_feasible"] = info["feasible"] if info else 1
        z["plan_reason"] = info["reason"] if info else ""
        z["planned_amount"] = info["planned_amount"] if info else 0.0

    minutes = sorted(set(plan_by_minute) | set(logs_by_minute))
    timeline = []
    for m in minutes:
        timeline.append(
            {
                "minute": m,
                "plan": plan_by_minute.get(m, []),
                "logs": logs_by_minute.get(m, []),
                "settled": m < state["current_minute"],
            }
        )

    current_plan = plan_by_minute.get(state["current_minute"], [])
    return {
        "state": state,
        "config": cfg,
        "zones": zones,
        "timeline": timeline,
        "current_plan": current_plan,
        "events": events,
        "drill": _drill_view(conn, zones),
    }
