# Flask 日志轮转控制台

一个可直接用 Docker Compose 启动的日志代际轮转演示/服务。它模拟发布过程：

- 轮转后立即创建并可写新日志（当前代）；
- 旧写端仍持有上一代文件的追加句柄，可在旧进程退出前补写；
- 读者凭不透明游标续读，每次最多 100 行；
- 读者只有在“上一代写端已关闭”且“上一代已读到 EOF”后，下一次请求才跨到新一代；
- 每个日志只保留当前代和上一代；
- 上一代写端未关闭时，再次轮转会返回 `409`，且不改动任何文件；
- 旧写端关闭后，拒绝再向该代追加；
- 轮转不检查读者游标，不等待读者；
- 游标指向的代际已回收时，返回缺口警告，并从最早保留文件的开头续读。
- 值班员可在日志页对选中文件按“故障请求标记”封存取证，下载含该段原文的完整日志行；
  封存逐行流式扫描，不会把整代日志读入内存。

## 故障请求封存（取证）

在页面“故障请求封存”卡片选择日志文件并填入故障请求标记后，服务会封存并下载片段。规则：

- **封存范围**：服务受理封存请求的那一刻，仍保留的各代，以及各代当时已经写完的行。
  受理之后才追加的行（即使发生在扫描期间）不计入本次片段。
- **扫描期间不冻结写入**：追加、关闭旧写端、轮转都可以继续；若某一代在扫描中途被轮转回收，
  封存句柄仍持有该文件 inode，范围内的匹配行会被完整收齐。
- **逐行流式扫描**：按行迭代文件对象，绝不把整代日志读入内存；匹配按字节子串（原文包含）判断。
- **排列与标注**：片段按代际先后（g1 → g2 …）和原行号排列，每行注明代际代号与原行号：
  `g3:7\t完整原文`。
- **并发限制**：同一日志已有封存请求在处理时，新封存请求返回 `409 SEAL_IN_PROGRESS`；
  不同日志的封存互不影响。
- **4 MiB 上限**：片段（含说明头）一旦超过 4 MiB，立即停止并返回 `413 SEAL_TOO_LARGE`，
  本次不产生新片段。
- **读写失败**：读取或写入片段失败时返回 `500 SEAL_IO_ERROR`，页面说明原因。
- **旧片段保留**：超限、IO 失败或没有匹配行（`404 SEAL_NO_MATCH`）都不会替换上一次成功封存；
  页面只展示并提供**最近一次成功封存**的片段下载，旧片段在失败后仍可下载。
- 片段与元数据持久化在 `LOG_DIR/.seals/`，服务重启后最近一次成功封存仍可下载。

### 封存 API

| 操作 | 主要路径 | 说明 |
| --- | --- | --- |
| 发起封存 | `POST /api/seal` | 别名 `/seal`、`/api/seals`、`/api/archive`、`/api/logs/seal` |
| 指定日志封存 | `POST /api/logs/<name>/seal` | 路径参数即日志文件 |
| 封存状态 | `GET /api/seal/status` | 最近一次成功封存、上次失败、是否处理中 |
| 下载片段 | `GET /api/seal/download?file=<name>` | 文本附件，无成功封存时 `404` |

标记字段支持 `marker`、`token`、`keyword`、`needle`、`query`、`q`。标记必填、不能含换行；
按原文子串匹配（正则元字符按普通字符处理）。

### 封存响应示例

```json
{
  "ok": true,
  "sealed": true,
  "seal_id": "seal-20261128T020841-92e852d0",
  "file": "app.log",
  "marker": "req-fault-42",
  "count": 5,
  "size_bytes": 320,
  "download_url": "/api/seal/download?file=app.log",
  "in_progress": false,
  "latest": {
    "seal_id": "seal-...",
    "marker": "req-fault-42",
    "count": 5,
    "size_bytes": 320,
    "scope": [
      {"generation_id": "g1", "file": "app.log.1", "line_count": 5, "writer_open": true},
      {"generation_id": "g2", "file": "app.log", "line_count": 1, "writer_open": true}
    ],
    "entries": [
      {"generation_id": "g1", "line_number": 1, "text": "[alpha] req-fault-42 ...", "codename": "alpha"}
    ]
  },
  "last_error": null
}
```

下载到的片段是带说明头的纯文本，数据行格式为 `代际代号:原行号<TAB>完整原文`。

## 快速开始

### Docker Compose

```bash
docker compose up --build
```

打开：

- <http://localhost:5000>
- 也映射了 <http://localhost:8000> 到容器的 `5000`

健康检查：

```bash
curl http://localhost:5000/healthz
```

日志默认持久化到宿主机的 `./logs`，容器内路径为 `/data/logs`。

### 本地运行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

默认监听 `0.0.0.0:5000`，日志目录默认为 `./logs`。可用环境变量：

- `LOG_DIR`：日志目录，默认 `./logs`；
- `PORT`：本地 `python app.py` 监听端口，默认 `5000`。

Docker/Gunicorn 固定使用单 worker、多线程，以保证进程内写端句柄和锁有效。

## 页面操作

页面提供以下控件：

1. **本地日志文件**：默认 `app.log`，可切换 `LOG_DIR` 内的其他相对路径。
2. **指定代号追加一行**：
   - 只填代号时，追加内容就是代号；
   - 同时填内容时，行格式为 `[代号] 内容`；
   - 写入端可选自动、当前新写端、上一代旧写端。
3. **轮转本地文件**：`app.log` 变为 `app.log.1`，再创建新的 `app.log`。
4. **关闭旧写端**：关闭上一代的实际追加句柄。
5. **凭游标续读**：填入接口返回的 `next_cursor`；`limit` 最大为 100，超过会截断为 100。

## 典型发布流程

```bash
BASE=http://localhost:5000

# 旧版本 g1 写一行
curl -sS -X POST "$BASE/api/append" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log","codename":"v1","message":"starting"}'

# 轮转：g1 成为上一代，g2 成为立即可写的新当前代
curl -sS -X POST "$BASE/api/rotate" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log"}'

# 新版本代号 v2 自动写当前 g2
curl -sS -X POST "$BASE/api/append" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log","codename":"v2","message":"new process"}'

# 旧版本代号 v1 在自动模式下仍回到未关闭的 g1 旧写端
curl -sS -X POST "$BASE/api/append" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log","codename":"v1","message":"old process catch-up"}'

# 读取旧代；到 EOF 后会显示 waiting_for_close=true，不会提前跨代
curl -sS "$BASE/api/read?file=app.log&limit=100"

# 上一代未关闭时，再次轮转被拒绝，原文件保持原状
curl -i -sS -X POST "$BASE/api/rotate" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log"}'

# 旧进程退出，关闭旧写端
curl -sS -X POST "$BASE/api/close-old-writer" \
  -H 'Content-Type: application/json' \
  -d '{"file":"app.log"}'

# 使用上一次响应的 next_cursor 再读，即跨到 g2
curl -sS "$BASE/api/read?file=app.log&cursor=<NEXT_CURSOR>&limit=100"
```

## 第二代轮转与游标回收

关闭上一代后可以再次轮转。此时更老的一代会被删除，只留下：

```text
app.log      # 当前代
app.log.1    # 上一代
```

如果读者仍拿着已删除代际的游标，下一次读取会得到：

```json
{
  "ok": true,
  "gap": true,
  "warning": "游标所在的第 g1 代文件已按保留策略回收，可能存在日志缺口；已从最早保留文件 app.log.1 的开头续读。",
  "generation_id": "g2",
  "lines": ["..."]
}
```

随后使用响应中的新 `next_cursor` 继续即可。

## HTTP API

所有 POST 接口同时接受 JSON 或表单字段。常用别名也已注册，便于不同测试习惯。

| 操作 | 主要路径 | 其他路径 |
| --- | --- | --- |
| 页面 | `GET /` | - |
| 健康检查 | `GET /healthz` | `GET /health` |
| 状态 | `GET/POST /api/state` | `/state` |
| 追加一行 | `POST /api/append` | `/append`, `/api/log`, `/api/write`, `POST /api/logs` |
| 轮转 | `POST /api/rotate` | `/rotate`, `/api/rotation` |
| 关闭旧写端 | `POST /api/close-old-writer` | `/close-old-writer`, `/api/close`, `/api/writer/close` |
| 游标读取 | `GET/POST /api/read` | `/read`, `/api/fetch` |
| 日志列表 | `GET /api/logs` | `/api/files` |
| 故障封存 | `POST /api/seal` | `/seal`, `/api/seals`, `/api/archive`, `POST /api/logs/<name>/seal` |
| 封存状态 | `GET /api/seal/status` | `/seal/status`, `/api/seals/latest` |
| 片段下载 | `GET /api/seal/download` | `/seal/download`, `/api/seals/download` |

### 追加参数

字段名支持常见别名：

- 文件：`file`、`filename`、`path`、`name`、`log`、`log_name`
- 代号：`codename`、`code`、`alias`、`marker`
- 内容：`message`、`content`、`text`、`msg`
- 完整行：`line`、`raw_line`
- 写入目标：`target`、`to`、`endpoint`、`generation`、`gen`
  - `auto`（默认）：若代号曾绑定到某个仍存在的代际写端，则复用；否则写当前代；
  - `current` / `new`：当前新写端；
  - `old` / `previous`：上一代旧写端；
  - `g1`、`g2` 或数字：指定代际。

一次请求只能追加一行；内嵌换行会返回 `400`。

### 读取响应关键字段

```json
{
  "ok": true,
  "lines": ["..."],
  "items": [{"number": 1, "generation_id": "g1", "text": "..."}],
  "count": 1,
  "limit": 100,
  "next_cursor": "c1_...",
  "cursor": "c1_...",
  "generation_id": "g1",
  "file": "app.log.1",
  "crossed": false,
  "gap": false,
  "warning": null,
  "has_more": false,
  "eof": true,
  "waiting_for_close": true,
  "can_cross": false
}
```

`cursor` 与 `next_cursor` 都是下一次请求可直接回传的新游标；响应也提供 camelCase 的 `nextCursor`。

## 实现说明

- `log_rotation.py`：不依赖 Flask 的状态机、文件句柄、游标编码和保留策略。
- `sealing.py`：封存取证，含受理快照、逐行流式扫描、4 MiB 上限、并发互斥和片段持久化。
- `app.py`：Flask 页面与 JSON/表单 API。
- `templates/index.html`、`static/app.js`、`static/style.css`：无构建步骤的前端。
- `.rotation-state.json` 是代际元数据，不是日志文件；重启后当前代写端会重新打开，无法跨进程保留的旧写端会被如实标记为已关闭。
- `.seals/` 位于日志根目录下，保存每个日志最近一次成功封存的片段（`seal-*.txt`）与元数据（`meta-*.json`）。
- 路径参数被限制在 `LOG_DIR` 内，避免 `../../` 任意文件读写。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

当前测试覆盖：

- 100 行上限和翻页；
- 旧写端开启时读者等待、不跨代；
- 关闭后才跨代；
- 未关闭时拒绝轮转且文件不变；
- 关闭后拒绝追加；
- 只保留当前/上一代；
- 已回收游标提示缺口并从最早保留文件开头续读；
- Flask 页面和 JSON/表单 API 主流程；
- 封存跨代收集、按代际与原行号排列并标注代号；
- 封存受理后追加的行不计入范围；
- 扫描中途轮转回收到的代际仍收齐匹配行；
- 同一日志封存互斥（409），不同日志互不影响；
- 片段超 4 MiB（413）或读写失败（500）时保留旧片段；
- 无匹配、空标记等校验；
- 封存在重启后仍可下载，且只保留最近一次成功片段；
- 封存逐行流式扫描，不读取整代文件。
