# 夜班接驳复盘台（nightbus）

Flask 单实例网页 + SQLite，供调度员凭**实到**与**实发**记录复盘夜班接驳：
登记实到分钟、上传发车交班单（含实发 CSV），再按接驳约定逐条判定
**可接 / 断接 / 待补**，并给出各站三类计数。

## 快速启动（Docker Compose）

```bash
docker compose up --build -d
# 打开 http://localhost:8000
```

首次打开在「约定导入」页点「一键载入内置样例约定」，或上传自己的约定 CSV。
SQLite 数据存放在命名卷 `nightbus-data`（容器内 `/data/nightbus.sqlite3`）。

无 Docker 时本地运行（与容器同样的单进程布局）：

```bash
python3 -m pip install -r requirements.txt
NIGHTBUS_DB=./data/nightbus.sqlite3 NIGHTBUS_SAMPLES=./samples \
  gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 app:app
```

## 数据模型与输入格式

所有分钟自服务日零点起算，**过午夜继续累加**：`24:00 = 1440`、`25:10 = 1510`，上限 `47:59`。
分钟字段既接受纯整数（`1450`），也接受时钟串（`24:10`）。

**接驳约定**（`samples/agreements.csv`，首次导入）：

```csv
stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes
中央站,A,A1,B,3,15
```

含义：到达线路 `arr_route` 的班次 `arr_trip` 在 `stop` 实到后，接驳线路
`conn_route` 从同站实发的班次，等待分钟须落在 `[min_minutes, max_minutes]`
内，**两端都含**。同一 `站点 + 到达班次 + 接驳线路` 约定唯一（表头支持中文别名）。

**实到分钟**（网页「实到登记」逐条录入或更正）：

- 按 `站点 + 到达线路 + 班次` 唯一；再次提交同一键即整行覆盖（更正）。

**发车交班单**（网页「发车交班单」上传）：

- 按 `站点 + 接驳线路` 提交，填写**单号**与已核齐的**首末分钟**（闭区间，含两端）；
- 附该区间的**实发 CSV**，表头 `conn_trip,departure_min`（班次号 + 实发分钟）；
  **零班次**可只上传表头，同样允许交单；
- 实发分钟必须落在所填区间内，否则整单退回；
- 同站同线的区间可以**相邻**（如 `[1441,1450]` 与 `[1451,1460]`），
  只要共享任意一分钟即判**重叠**，整单退回；
- **更正**交班单时按**原单号整份替换**：站点、接驳线路不可改，区间与实发整体替换；
  单号不能新建，替换失败（重叠、CSV 越界等）时原单原样保留。

## 复盘判定规则

对每条约定，窗口以**已保存的实到分钟**起算：

```
窗口 = [实到分钟 + min_minutes, 实到分钟 + max_minutes]   # 含两端，过午夜继续累加
```

1. **缺实到** → `待补`，注明「缺实到」。
2. 窗口内有已保存的实发班次 → `可接`，逐条列出班次、实发分钟、等待分钟与来源交班单；
   **同一班次不能接自己**（到达与接驳为同一线路时，跳过同号班次）。
3. 窗口内无实发班次：
   - 同站同线的已保存交班单**合起来覆盖整个窗口** → `断接`（零班次交班单覆盖也算数）；
   - 覆盖不全或根本没有交班单 → `待补`，注明缺哪段发车记录，并给出具体缺口区间。

判定全部实时来自**同一份已保存数据**：`actual_arrivals`（实到）与
`handover_forms`/`departure_rows`（交班单与实发）。没有任何缓存或派生快照，
所以同一次查询里的约定明细与各站三类计数必然一致；改单期间照常可以补录实到，
查询始终读已保存的实到与原交班单，更正成功后其间保存的实到自动计入。

## 页面

- **总览**：约定 / 实到 / 交班单 / 实发数量，各站三类计数，最近交班单。
- **实到登记**：按站点、到达线路、班次录入或更正实到分钟，可筛选查看。
- **发车交班单**：提交新单（含零班次）、查看已保存单、进入按原单号更正。
- **交班单详情 / 更正**：区间与全部实发；整份替换表单，失败保留原单。
- **接驳复盘**：按站点、到达线路、接驳线路、状态筛选；同页给出各站三类计数；
  点详情看窗口内实发班次、等待分钟、来源单号与覆盖窗口的交班单。
- **约定导入**：首次导入约定 CSV 或一键载入样例。
- **操作日志**：实到登记、交班单提交 / 更正、约定导入全部留痕。

## 命令行只读试算

```bash
python check_dry_run.py --db data/nightbus.sqlite3
python check_dry_run.py --db data/nightbus.sqlite3 --stop 中央站 --json
```

退出码：`0` 无断接，`1` 存在断接，`2` 输入 / 数据库错误。只读，不写库。

## 样例文件

| 文件 | 说明 |
| --- | --- |
| `agreements.csv` | 8 条接驳约定，含跨午夜窗口（23:58、25:20 等） |
| `departures_b_central_1.csv` / `_2.csv` | 中央站 B 线两段实发（可演示相邻区间） |
| `departures_c_eastgate.csv` | 东门 C 线实发 |
| `departures_empty.csv` | 仅表头，演示零班次交班单 |

## 测试

```bash
python3 -m pip install pytest
python3 -m pytest -q
```

`scripts/smoke_run.sh` 对真实 gunicorn 进程做端到端冒烟（需先启动服务并设置
`NIGHTBUS_DB`），覆盖跨午夜判定与「改单期间补录实到 + 失败保留原单」两个规定场景。

## 实现说明

- `nightbus/parsing.py`：约定 / 实发 CSV 解析与校验（编码、表头别名、整数或
  HH:MM 分钟、跨午夜、重复行、区间越界）。
- `nightbus/db.py`：SQLite 表结构。`actual_arrivals` 存实到（唯一键可 upsert）；
  `handover_forms` + `departure_rows` 存交班单与实发，外键级联。
- `nightbus/service.py`：判定核心。每次查询现场拼出实发索引与交班单索引，
  闭区间窗口匹配、自接班次排除、相邻区间合并覆盖与缺口计算；写操作均在
  `BEGIN IMMEDIATE` 单事务内，失败回滚。
- `nightbus/web.py`：Flask 路由与表单（CSRF 保护、16 MB 上传上限）。
- 单实例部署（gunicorn 1 worker + 4 threads），SQLite WAL + busy_timeout。

## 已验证 / 未完成

已验证（本机，Python 3.11 + Flask 3.1.3 + gunicorn 23.0.0）：

- 47 个 pytest 用例全部通过（解析校验、窗口含两端、跨午夜累加、自接排除、
  区间相邻 / 重叠、整份替换失败保留原单、各站三类计数一致性、完整 HTTP 流程）。
- 用与镜像相同的 `/app + /data + gunicorn 1 worker/4 threads` 布局实跑
  `scripts/smoke_run.sh`：跨午夜的可接 / 断接 / 待补判定正确；改单期间补录的
  实到在更正成功后计入，失败更正不动原单；重叠交单返回中文退回提示。

未完成 / 已知限制：

- 本机没有 Docker 守护进程，`docker compose up --build` 未能实跑；Dockerfile 与
  compose 文件沿用已验证的目录布局与启动命令，但镜像未在本机实际构建。
- 约定只能首次导入，网页上没有增删改约定的入口（需清库重导）。
- 交班单提交后没有删除入口；只能按原单号更正。
- 无登录 / 权限控制，适合内网单实例；生产请置于反向代理与鉴权之后并改
  `NIGHTBUS_SECRET_KEY`。
- 未做 i18n、Excel 上传与多服务日 / 历史回看。
