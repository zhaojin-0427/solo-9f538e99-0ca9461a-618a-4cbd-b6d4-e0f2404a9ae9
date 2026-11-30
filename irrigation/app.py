"""Flask 网页层：配置录入、按分钟推进、故障注入、检修演练与状态展示。"""

from __future__ import annotations

import os
from typing import List

from flask import Flask, flash, g, redirect, render_template, request, url_for

from engine import (
    advance,
    apply_drill_advice,
    get_dashboard,
    get_db,
    init_db,
    register_valves,
    reset,
    save_configuration,
    save_drill_setup,
)
from drill import MAX_SEGMENTS, MAX_VALVED_SEGMENTS, DrillValidationError

DB_PATH = os.environ.get("IRRIGATION_DB", "/data/irrigation.db")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "community-garden-dev-key")


def get_conn():
    """每个线程/请求一个独立 SQLite 连接（SQLite 连接不可跨线程共享）。"""
    if "db_conn" not in g:
        g.db_conn = get_db(DB_PATH)
        init_db(g.db_conn)
    return g.db_conn


@app.teardown_appcontext
def _close_conn(exc):
    conn = g.pop("db_conn", None)
    if conn is not None:
        conn.close()


def _parse_int_minute(value: str, field: str) -> int:
    value = (value or "").strip()
    if not value:
        raise ValueError(f"{field}不能为空")
    try:
        n = int(value)
    except ValueError as exc:
        raise ValueError(f"{field}必须是整数分钟") from exc
    if n < 0:
        raise ValueError(f"{field}不能为负")
    return n


def _parse_positive_float(value: str, field: str) -> float:
    value = (value or "").strip()
    if not value:
        raise ValueError(f"{field}不能为空")
    try:
        n = float(value)
    except ValueError as exc:
        raise ValueError(f"{field}必须是数字") from exc
    if n <= 0:
        raise ValueError(f"{field}必须大于 0")
    return n


def _read_zones_from_form() -> List[dict]:
    names = request.form.getlist("name")
    targets = request.form.getlist("target")
    flows = request.form.getlist("flow")
    starts = request.form.getlist("window_start")
    ends = request.form.getlist("window_end")
    priorities = request.form.getlist("priority")

    # 以名称行数为准（浏览器对 6 行输入框逐行提交，空值也会提交），
    # 其余字段缺失时按空串处理。
    row_count = len(names)
    if row_count > 6:
        raise ValueError("最多支持 6 个分区")

    def cell(values, i):
        return values[i] if i < len(values) else ""

    zones: List[dict] = []
    for i in range(row_count):
        name = cell(names, i).strip()
        row_values = [
            cell(targets, i), cell(flows, i),
            cell(starts, i), cell(ends, i), cell(priorities, i),
        ]
        if not name and not any(v.strip() for v in row_values):
            continue  # 整行留空 = 不使用该分区
        if not name:
            raise ValueError(f"第 {i + 1} 行分区名称不能为空")
        target = _parse_positive_float(cell(targets, i), f"第 {i + 1} 行目标水量")
        flow = _parse_positive_float(cell(flows, i), f"第 {i + 1} 行流量")
        ws = _parse_int_minute(cell(starts, i), f"第 {i + 1} 行窗口开始")
        we = _parse_int_minute(cell(ends, i), f"第 {i + 1} 行窗口结束")
        if we < ws:
            raise ValueError(f"第 {i + 1} 行窗口结束分钟不能早于开始分钟")
        priority = _parse_int_minute(cell(priorities, i), f"第 {i + 1} 行优先级")
        zones.append(
            {
                "name": name,
                "target": target,
                "flow": flow,
                "window_start": ws,
                "window_end": we,
                "priority": priority,
            }
        )
    if not zones:
        raise ValueError("至少需要录入 1 个分区（最多 6 个）")
    return zones


@app.route("/")
def index():
    conn = get_conn()
    dashboard = get_dashboard(conn)
    return render_template("index.html", d=dashboard)


@app.route("/configure", methods=["POST"])
def configure():
    conn = get_conn()
    try:
        pump_limit = _parse_positive_float(
            request.form.get("pump_limit", ""), "水泵每分钟供水上限"
        )
        zones = _read_zones_from_form()
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))

    horizon_end = max(z["window_end"] for z in zones)
    save_configuration(conn, pump_limit, horizon_end, zones)
    flash("配置已保存，初始计划已生成。", "ok")
    return redirect(url_for("index"))


@app.route("/tick", methods=["POST"])
def tick():
    conn = get_conn()
    result = advance(conn)
    if not result.get("ok"):
        flash(result["error"], "error")
    else:
        flash(f"第 {result['minute']} 分钟已按计划结算。", "ok")
    return redirect(url_for("index"))


@app.route("/fault", methods=["POST"])
def fault():
    conn = get_conn()
    try:
        zone_id = int(request.form.get("zone_id", ""))
    except ValueError:
        flash("请选择故障分区。", "error")
        return redirect(url_for("index"))
    actual_raw = request.form.get("actual_amount", "").strip()
    try:
        actual = float(actual_raw) if actual_raw else 0.0
    except ValueError:
        flash("故障分钟实灌量必须是数字（留空按 0 处理）。", "error")
        return redirect(url_for("index"))
    if actual < 0:
        flash("故障分钟实灌量不能为负。", "error")
        return redirect(url_for("index"))
    result = advance(conn, faults={zone_id: actual})
    if not result.get("ok"):
        flash(result["error"], "error")
    else:
        flash(
            f"第 {result['minute']} 分钟故障已按实灌 {actual:g}L 结算，剩余计划已重排。",
            "ok",
        )
    return redirect(url_for("index"))


@app.route("/reset", methods=["POST"])
def reset_route():
    conn = get_conn()
    reset(conn)
    flash("已清空全部数据（含检修演练），可重新录入配置。", "ok")
    return redirect(url_for("index"))


# --------------------------------------------------------------------------- #
# 检修演练
# --------------------------------------------------------------------------- #

def _read_drill_form(conn) -> dict:
    """解析演练配置表单：泵/接头节点、24 行管段、分区绑定与须保供勾选。"""
    pump_node = request.form.get("pump_node", "").strip()
    joint_node = request.form.get("joint_node", "").strip()

    node_a_list = request.form.getlist("seg_node_a")
    node_b_list = request.form.getlist("seg_node_b")
    has_valve_list = request.form.getlist("seg_has_valve")  # 勾选值为 "on"

    def cell(values, i):
        return values[i] if i < len(values) else ""

    segments: List[dict] = []
    valved_count = 0
    for i in range(MAX_SEGMENTS):
        a = cell(node_a_list, i).strip()
        b = cell(node_b_list, i).strip()
        if not a and not b:
            continue  # 空行跳过
        has_valve = 1 if cell(has_valve_list, i) == "on" else 0
        valved_count += has_valve
        segments.append(
            {"id": i + 1, "node_a": a, "node_b": b, "has_valve": has_valve}
        )
    if valved_count > MAX_VALVED_SEGMENTS:
        raise DrillValidationError(f"带阀管段最多 {MAX_VALVED_SEGMENTS} 段")

    zones = [
        dict(r) for r in conn.execute("SELECT id, name FROM zones ORDER BY id")
    ]
    bound_nodes = request.form.getlist("zone_node")
    must_supply = set(request.form.getlist("zone_must"))
    bindings = []
    for idx, z in enumerate(zones):
        node = cell(bound_nodes, idx).strip()
        must = 1 if str(z["id"]) in must_supply else 0
        if must and not node:
            raise DrillValidationError(
                f"分区 {z['name']} 勾选了须保供，但未绑定管网节点"
            )
        bindings.append(
            {"zone_id": z["id"], "node": node, "must_supply": must}
        )

    return {
        "pump_node": pump_node,
        "joint_node": joint_node,
        "segments": segments,
        "bindings": bindings,
    }


@app.route("/drill/setup", methods=["POST"])
def drill_setup():
    conn = get_conn()
    cfg = conn.execute("SELECT id FROM config WHERE id = 1").fetchone()
    if cfg is None:
        flash("请先录入灌溉配置，再开展检修演练。", "error")
        return redirect(url_for("index"))
    try:
        form = _read_drill_form(conn)
        save_drill_setup(conn, **form)
    except (DrillValidationError, ValueError) as exc:
        flash(f"演练配置未保存：{exc}", "error")
        return redirect(url_for("index"))
    flash("检修演练配置已保存，可按现场阀位逐只登记阀门。", "ok")
    return redirect(url_for("index"))


@app.route("/drill/valves", methods=["POST"])
def drill_valves():
    """登记全部阀门的现场状态（整表提交；卡住的阀固定当前阀位）。"""
    conn = get_conn()
    segment_ids = request.form.getlist("segment_id")
    registrations = []
    for raw_id in segment_ids:
        try:
            seg_id = int(raw_id)
        except ValueError:
            continue
        prefix = f"valve_{seg_id}"
        # 单选按钮：open / close；未提交（理论上不会）默认按打开处理。
        is_open = 1 if request.form.get(prefix) != "close" else 0
        stuck = 1 if request.form.get(f"{prefix}_stuck") == "on" else 0
        registrations.append(
            {"segment_id": seg_id, "is_open": is_open, "stuck": stuck}
        )
    try:
        register_valves(conn, registrations)
    except DrillValidationError as exc:
        flash(f"阀门登记未生效：{exc}；其余已登记状态保留。", "error")
        return redirect(url_for("index"))
    flash("已按现场阀位重新核对检修条件，结论仅供操作参考。", "ok")
    return redirect(url_for("index"))


@app.route("/drill/apply", methods=["POST"])
def drill_apply():
    conn = get_conn()
    try:
        summary = apply_drill_advice(conn)
    except DrillValidationError as exc:
        flash(f"无法套用建议：{exc}", "error")
        return redirect(url_for("index"))
    if not summary["applied"]:
        flash("现场阀位已与最少改阀建议一致，无需扳动阀门。", "ok")
    else:
        flash(
            f"已套用建议：共需改动 {summary['changes']} 只阀，"
            f"已更新管段 {', '.join(map(str, summary['applied']))} 的登记阀位，"
            "请现场核对后再操作。",
            "ok",
        )
    return redirect(url_for("index"))



if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
