# 行道树普查核对系统（CSV × GB18030 DBF）

行道树普查表从旧 GIS 导出后、入仓前的核对工具。用 Flask 提供网页：分别上传
**原始 UTF-8 CSV** 与 GIS 回传的 **GB18030 DBF**（两表相同列名、字段均为文本），
按唯一树号逐树核对，报出缺失 / 多出 / 标删 / 活跃重复 / 字段不符（含两边原值）
与无法解码的 DBF 物理行；报送原始字节和核查结论全部存入 SQLite。只有与两份
**现行表**完全一致的核查才能开放当前回传表下载入仓；任一表换报即撤下旧交接，
旧核查保留供复核但不能放行。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 浏览器打开 http://localhost:8000
docker compose logs -f      # 看日志
docker compose down         # 停止（数据在命名卷 census-tree-reconcile-data）
docker compose down -v      # 停止并清空 SQLite 数据
```

镜像基于 `python:3.12-slim`，用 gunicorn（2 worker + 线程）启动 `run:app`，
容器内带 `/healthz` 健康检查；SQLite 数据库位于容器内 `/app/data/census.db`，
由命名卷 `census-data` 持久化。

## 本地运行（开发/自测）

需要 Python 3.11+：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 生成/刷新 samples/ 下的三个样例文件（仓库已附带生成好的文件）
python tools/generate_samples.py

python run.py                # http://127.0.0.1:8000
# 或生产方式：
# gunicorn --bind 0.0.0.0:8000 --workers 2 --threads 4 run:app
```

可用环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CENSUS_DATA_DIR` | `./data` | SQLite 与 WAL 文件目录 |
| `PORT` | `8000` | `run.py` 开发服务器端口 |
| `FLASK_DEBUG` | `0` | 设为 `1` 开启 Flask 调试 |

## 网页与样例

工作台分四步：

1. 上传原始 UTF-8 CSV（带 BOM 也可识别；非 UTF-8 会明确报错）；
2. 上传 GIS 回传 GB18030 DBF（自研只读解析器，无需第三方 DBF 库）；
3. 选择唯一树号列（默认按 `树号/唯一树号/tree_id/...` 自动识别），点击“开始核查”，
   后台执行并在详情页自动刷新；
4. 查看逐树结论；全部一致且核查对应当前两份表时，绿色放行区出现
   **下载当前回传表**（下载的是 SQLite 中留存的现行 DBF 原始字节，响应头带
   `X-Released-Check-Id` / `X-Released-Sha256`）。

页面顶部与样例卡片提供三个样例文件下载，以及两个一键载入按钮：

| 文件 | 说明 |
| --- | --- |
| `samples/sample_original_utf8.csv` | 8 棵树 T001–T008 的原始 UTF-8 CSV（带 BOM；T001/T008 个别字段尾部带 ASCII 空格） |
| `samples/sample_return_with_issues_gb18030.dbf` | 9 条记录的问题回传表，覆盖全部差异类型 |
| `samples/sample_return_clean_gb18030.dbf` | 8 条活跃记录、忽略填充/尾空格后与 CSV 完全一致 |

“一键载入**含差异样例**”后应看到：

- 缺失 2 棵：`T003`（回传表无此树）、`T004`（DBF 物理行 3 带 `*` 标删，按缺失）；
- 多出 1 棵：`T009`（DBF 物理行 9）；
- 活跃重复树号 1 组：`T006`（物理行 5、6）；
- 字段不符 4 处（3 组）：`T002` 树种（法桐→樟树，物理行 2）、`T005` 胸径（19.6→20.5）
  与位置被截短（`解放大道200号`→`解放大道`，物理行 4，页面与报告标“疑似截短”）、
  `T006` 第二条位置（园林路17号→18号，物理行 6）；
- GB18030 解码失败 1 行：**DBF 物理行 7（树号 T007，字段“备注”，非法字节 `FF`）**；
- `T001`、`T008` 仅末尾 ASCII 空格不同，判定一致（页面用 `␠` 标出被忽略的尾空格）。

随后点“一键载入**完全一致样例**”（CSV 字节相同会去重，仅 DBF 换版），重新核查
即通过并开放下载；此时旧的差异核查仍可在记录列表/详情中查看，但标记
“已换报·仅供复核”，下载保持 403。

每份核查还可导出 UTF-8（带 BOM，Excel 可直接打开）的 CSV 核对报告
`/checks/<id>/report.csv`，把所有问题展平为“类别/树号/物理行/字段/两边原值/说明”。

## 核对口径（实现要点）

- **键与文本归一化**：树号和所有字段比较前仅 `str.rstrip(" ")`，即只去掉末尾
  U+0020 ASCII 空格；制表符、全角空格、前导空格保留并参与比对。DBF 定长字段
  右侧的 0x20 填充因此被自然忽略；页面展示的是未归一化原值，尾空格以 `␠` 可视化。
- **DBF 解析**（`app/dbf_reader.py`，纯标准库）：解析 dBase 头（记录数、头长、
  记录长）与 32 字节字段描述符；数据记录按 `头长 + i*记录长` 定位，首字节
  `*` 判标删；每个字段切片单独以 `gb18030` 严格解码。失败记录给出
  **从 1 开始的数据物理行号**、字节偏移、出错字段、十六进制与原因，且不参与比对
  （树号列本身可解码时会把树号带入错误条目，并避免再重复报缺失）。
- **问题分类**：`missing`（`absent` / `dbf_marked_deleted`）、`extra`、
  `duplicates`（仅 DBF 活跃行，含物理行与各行原值）、`mismatches`
  （逐树 × 每条活跃 DBF 行 × 字段，含 `csv_raw/dbf_raw` 原值与归一化值）、
  `decode_errors`、列结构不一致、空树号；CSV 自身重复树号作为提示列出。
- **一致判定**：列集合一致且上述阻塞项全部为零时 `consistent=true`。

## 换报、旧核查与放行语义

- `table_versions` 保存每个角色（`csv`/`dbf`）的每次报送：原始字节以 BLOB 入
  SQLite、SHA-256、文件名、编码、表头、行数、解码错误数、时间与来源。
- 同一角色上传与**现行版本 SHA-256 相同**的文件视为重复报送，返回 `unchanged`，
  不产生新版本、不撤下交接；内容不同则插入新版本，“现行表”即每角色最新版本。
- `checks` 每条核查固定引用当时的 CSV/DBF 版本对，后台线程执行，结论 JSON 完整
  落库（含状态、耗时、错误堆栈）。核查进行中换报不影响已在跑的核查（字节已读入），
  其结果保留；列表/详情用 `current` 标记它是否仍对应现行版本对。
- 放行下载 `GET /release/current-dbf` 服务端强制条件：存在
  `status=done AND consistent=1` 且版本对 == 当前两角色最新版本的核查，否则
  返回 403 拦截页。因此“旧一致核查 + 新换报”永远不能放行；下载动作写审计事件。
- `audit_events` 记录报送、重复报送、核查开始/完成/失败、放行下载等留痕，
  工作台底部展示最近 12 条。
- 服务进程重启时，启动恢复会把上一进程遗留的 `running` 核查标记为 `failed`
  （后台线程已随进程退出），记录保留并提示重新发起，不会出现永久“核查中”。

## 主要 HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/` | 工作台页面（含现行版本、放行状态、核查历史、留痕） |
| `GET` | `/healthz` | 健康检查 |
| `POST` | `/api/uploads/<csv\|dbf>` | multipart 字段 `file` 上传报送表 |
| `POST` | `/api/samples/load` | JSON `{"kind":"issues"\|"clean"}` 一键载入样例 |
| `GET` | `/samples/<name>` | 下载 `samples/` 样例文件（白名单） |
| `POST` | `/api/checks` | JSON `{"key_column":"树号"}`（可空，自动识别）创建后台核查 |
| `GET` | `/api/checks/<id>` | 轮询核查状态与完整结论 |
| `GET` | `/checks/<id>` | 核查详情页（运行中自动轮询刷新） |
| `GET` | `/checks/<id>/report.csv` | 导出展平的 UTF-8 BOM 核对报告 |
| `GET` | `/release/current-dbf` | 闸门后的现行 DBF 下载（不合格 403） |
| `GET` | `/api/state` | 工作台完整状态 JSON |

## 目录结构

```
app/
  __init__.py        # 应用工厂、ws 原值尾空格可视化过滤器
  db.py              # SQLite schema、连接、数据目录
  dbf_reader.py      # GB18030 DBF 二进制解析（物理行/标删/解码错误）
  reconcile.py       # 纯函数核对引擎 + 报告展平
  sample_data.py     # 内置样例数据与 DBF 字节构造器
  services.py        # 入库、后台核查、现行版本/放行判定、状态装配
  routes.py          # Flask 路由与下载闸门
  templates/         # base / index / check_detail / release_blocked
  static/            # style.css、app.js（上传、样例、轮询）
samples/             # 三个可下载样例（由 sample_data 生成）
tests/self_test.py   # 14 项核心规则 + Flask 端到端自测
tools/generate_samples.py
Dockerfile  docker-compose.yml  .dockerignore  requirements.txt  run.py
```

## 自测与实测结果

- `python3 tests/self_test.py`：**15 个用例全部通过**（Python 3.11 + Flask 3.1.3）。
  覆盖：尾空格归一化口径；DBF 字段/标删/物理行/非法字节；差异样例全部类别计数
  （缺失 2、多出 1、重复 1 组 2 行、不符 4 处含 1 处疑似截短、解码失败物理行 7）；一致样例
  `consistent=True`；UTF-8 BOM；列不一致阻塞；以及 Flask 测试客户端端到端
  （非法 UTF-8 400、上传→核查→403 拦截→载入一致样例→新核查通过→下载字节与
  样例 DBF `cmp` 完全一致→旧核查 stale 但结果保留→换 CSV 后放行撤销且报出
  新增 T100→同字节重复上传幂等→样例下载白名单→空数据目录 409）。
- 另以真实进程做过三轮 curl 冒烟：`python run.py`（Flask 开发服务器，:8011）、
  `gunicorn --workers 2 --threads 4 run:app`（:8012，与容器 CMD 一致）、
  以及加入“疑似截短”标记后的最终代码（:8013）。实测差异流程各页面 HTTP 200、
  问题清单关键词齐全（含 `疑似截短` 徽标、`T007` 与物理行 7、尾空格 `␠` 标记）；
  一致流程 `GET /release/current-dbf` 返回 200、`Content-Disposition` 正确、
  `X-Released-Check-Id/X-Released-Sha256` 存在，下载文件与
  `samples/sample_return_clean_gb18030.dbf` 逐字节相同（`cmp` 一致）；
  报告 CSV 首字节为 `EF BB BF`，解码失败行含 `T007,,7,备注,ff…`，
  截短行类别为 `字段不符-疑似截短,T005,…,位置,解放大道200号,解放大道…`；
  不合格/换报后下载均为 403；gunicorn 双 worker 下后台核查与跨 worker 轮询正常，
  错误日志无异常。
- `docker-compose.yml` 已用 PyYAML 解析校验通过；`python -m compileall` 全部通过。

## 未完成项 / 已知限制

- **本构建环境没有 Docker / 容器运行时**（`docker`、`podman` 均不存在），因此
  未实际执行 `docker compose build/up`；Dockerfile 与 compose 按标准
  python:3.12-slim + gunicorn 编写，且容器启动命令已用本机同版本 gunicorn
  双 worker 实测。请在有 Docker 的环境执行 `docker compose up --build` 做最终
  确认；如构建机离线，需先配置 PyPI 镜像或预置基础镜像。
- 面向单机/内网班组使用，**未做登录鉴权与多用户权限**；公网暴露前应加反向代理
  鉴权（或仅监听内网）。上传上限 256MB。
- DBF 解析器针对本任务约定的 dBase 风格**字符型文本表**（版本 0x03 系、定长
  字段）；对带 memo（0x83/0x8B）、Visual FoxPro 特殊结构或非标准页头的 DBF
  未做完整兼容——遇到结构损坏会明确报错并要求重新导出。
- 核对为同步纯内存计算 + 后台线程；超大表（数十万行以上）下单次核查耗时与内存
  会随结果 JSON 体积增长，当前规模（行道树普查，通常数万行内）足够。
- 未包含自动化浏览器（UI 点击）测试；前端逻辑较薄，已通过真实 HTTP + 页面
  HTML 内容核验覆盖。
