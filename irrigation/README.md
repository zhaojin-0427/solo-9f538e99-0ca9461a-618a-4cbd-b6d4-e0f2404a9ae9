# 社区花园 · 缺水日分区灌溉调度系统

Flask + SQLite 实现的分区灌溉排程与按分钟结算系统，支持阀门故障按实结算并自动重排，
数据持久化到 SQLite，容器/进程重启后可继续未完成的灌溉。

## 功能

- 录入 **最多 6 个分区**：目标水量（L）、流量（L/min）、可灌时间窗（分钟闭区间）、
  优先级（数字越小越优先），以及水泵每分钟供水上限（L/min）。
- 自动生成计划：
  - 每分钟同时开启的阀门流量之和 **不超过水泵供水上限**；
  - 只在分区时间窗内灌水，**不跨窗口**；
  - 按优先级 **尽量多完成**（先满足高优先级，再用剩余能力安排低优先级）；
  - 同优先级内按分区编号排序，并把每个分区的灌水分钟安排成 **尽量少的连续段**，减少启停；
  - 最后一分钟按残量结算，不会超灌。
- 按分钟推进：每分钟结算后写入不可变的分钟日志，页面展示计划、累计实灌量、故障状态与事件。
- 阀门故障：
  - 当前分钟 **按实际流量结算**（实灌量在 0 ~ 阀门额定流量之间，可在页面填写）；
  - **已结算分钟不可重算**（整分钟冻结，历史计划与日志保留）；
  - 故障分区剩余水量只扣减实灌部分，**未完成水量不会重复计入**，且该阀门退出后续排程；
  - 其余分区在 **余下窗口内自动重新排程**，无法完成时给出具体原因（窗口不足 /
    流量超泵上限 / 窗口内可行分钟被高优先级占满等）。
- 重启续跑：全部状态存于挂载卷中的 SQLite 文件，重启后从当前分钟继续。

## 目录结构

```
irrigation/
├── app.py              # Flask 路由、表单校验（每请求独立 SQLite 连接）
├── engine.py           # SQLite 持久化、按分钟推进/结算、故障重排、终态判定
├── scheduler.py        # 纯函数调度核心（无框架依赖，可独立单测）
├── templates/index.html
├── tests/
│   ├── test_scheduler.py  # 调度/引擎单元测试（仅标准库）
│   └── test_web.py        # Flask 表单全流程冒烟测试（需 Flask）
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器访问 http://localhost:5000
```

SQLite 数据文件位于命名卷 `irrigation-data` 内的 `/data/irrigation.db`；
`docker compose restart` 或宿主机重启后数据保留、运行可继续。
停止并清空数据：

```bash
docker compose down            # 保留数据卷
docker compose down -v         # 同时删除数据卷
```

## 本地运行（不用 Docker）

```bash
pip install -r requirements.txt
IRRIGATION_DB=./irrigation.db python app.py
# 或：gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 4 app:app
```

## 测试

```bash
# 核心逻辑仅依赖标准库：
python3 -I -m unittest discover -s tests -v

# 含网页层（需先安装 requirements.txt）：
python3 -m unittest discover -s tests -v
```

## 关键设计与不变量

| 主题 | 处理方式 |
| --- | --- |
| 时间 | 相对起点的分钟序号；窗口为闭区间 `[window_start, window_end]` |
| 供水约束 | 每分钟计划阀门 `sum(flow) <= pump_limit`，重排时把已结算分钟的**实灌流量**计入占用 |
| 少启停 | 每轮贪心选取最长的连续可行分钟段，并优先贴近上次灌水分钟延续 |
| 故障结算 | 故障分钟按实灌量写 `minute_logs(settled=1)`，分区 `remaining` 只扣实灌量 |
| 不可重算 | 已结算分钟进入冻结集合，重排只作用于当前分钟及之后，历史计划保留并标记 `settled` |
| 空闲分钟 | 窗口内暂无可行计划时允许时钟空转，窗口耗尽或无活动分区才结束 |
| 并发 | gunicorn 单 worker + 多线程；每请求独立连接，SQLite WAL + busy_timeout 串行化写事务 |

## 已知限制 / 余项

- 时间为相对分钟序号，需人工点击推进（或外部定时器调用 `POST /tick`），未接真实时钟。
- 调度为带最少连续段目标的贪心算法，满足题意的优先级与可行性约束，但不做全局最优证明。
- 故障实灌量以页面人工录入为准，未对接真实传感器/PLC。
- 单实例部署；多实例横向扩展需更换为带行锁的数据库。
