# 独立验收报告：网页监控 + AI 摘要推送

> 验收角色：**verifier（独立验收者，不参与功能实现）**
> 验收对象：`C:\projects\web-monitor-ai`（发布前路径已脱敏）
> 验收日期：2026-12-16（Asia/Shanghai）
> 对照依据：上一级目录《网页监控项目提示词.md》（下称“原始提示词”）与本任务验收要求
> 报告路径：`docs/verification.md`（README 第 447 / 488 / 576 行引用本报告，目录结构第 104 行列出）

---

## 0. 结论摘要

| 项目 | 结果 |
| --- | --- |
| 总体结论 | **可交付**（无 P0 / P1 缺陷；验收中发现 2 个 P2，已由 lead 修复并经本 verifier 独立复验；无遗留阻塞项） |
| 全量自动化测试（最终冻结状态） | **`231 passed in 38.85s`**（exit 0，无 failed / skipped / xfailed，无 warnings summary） |
| 独立验收测试 `tests/test_e2e_acceptance.py` | **22 个用例全部通过**，`15.01s`（全离线、临时 DB/YAML、本地 Mock、不写项目数据） |
| 真实 `--check` 自检 | exit 0，`1.83s`；项目 DB 字节/mtime/4 条记录均未变；仅向 `logs/monitor.log` 追加 1 行（66 字节） |
| 真实网络 `--once`（临时副本） | exit 0，`32.7s`；3/3 目标抓取、解析、降级摘要、入库成功（无 `.env` → 降级模式、推送全部 `skipped`）；临时库 3 条记录哈希与项目真实运行记录一致 |
| Streamlit 真实启动（无头 Edge） | HTTP 200；页面标题、指标 `3/3/4/0`、目标表 3 行、历史表 4 行正常；无 traceback、无控制台/页面错误；停止后端口不可达、无残留进程 |
| 真实第三方推送 / 真实大模型 | **未真实发送/调用**（项目无 `.env`、无真实密钥）；已用本地 Mock HTTP + 假 SMTP 做等价验证；真实送达与模型输出需用户填 `.env` 后验证（见第 9 节） |
| 缺陷修复 | P2-1（`streamlit>=1.49` 未覆盖 `LinkColumn alignment`）已修复为 `>=1.56`；P2-2（全新数据库首次并发初始化 `database is locked`）已用 `_enable_wal` 重试/降级 + `_INIT_LOCK` 修复，3 个回归用例 + 本 verifier 独立并发复验通过 |

**验收期间代码状态说明（重要）**：验收期间项目经 lead 做过集成收尾修改（README 新增、`config.py` 导入时创建 `data/`/`logs/`、`requirements.txt` 与 `README.md` 的 Streamlit 版本、`core/storage.py` 的 WAL 初始化修复、`tests/test_storage_fresh_init.py` 新增）。因此本报告**所有最终数字均以 2026-12-16 02:28 之后冻结的最终状态重新执行得到**；早期 206 通过的基线仅作为历史对照，不作为最终结论。

---

## 1. 验收环境

| 项目 | 实测值 |
| --- | --- |
| 操作系统 | Windows 10/11（当前主机） |
| Python | **3.13.15**（`C:\Python313`，全局环境，**未创建虚拟环境**；`pip 26.2.1`） |
| 项目路径 | `C:\projects\web-monitor-ai`（发布前路径已脱敏） |
| 关键依赖（实测版本） | requests 2.34.2、beautifulsoup4 4.15.0、lxml 6.1.3、APScheduler 3.11.3、openai 3.69.1、python-dotenv 1.2.4、PyYAML 6.0.3、streamlit 1.68.0、pandas 3.1.0、pytest 9.1.1；浏览器验证用 playwright 1.66.0 + 系统 Edge（`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`） |
| 运行环境文件 | 项目根**无 `.env`**（`Test-Path .env == False`）；`.env.example` 为模板；`monitors.yaml` 为 3 个公开站点目标 |
| 最终冻结快照（关键 mtime） | `core/storage.py` 02:27:13、`tests/test_storage_fresh_init.py` 02:27:19、`requirements.txt` 02:27:59、`README.md` 02:28:08、`config.py` 02:22:54、`app.py`/`main.py`/`core/scheduler.py`/`core/summarizer.py` 02:16:57、`.gitignore` 02:28:55 |

代码规模（验收时，行数含空行）：`config.py` 850、`main.py` 299、`app.py` 1298、`core/fetcher.py` 689、`core/parser.py` 323、`core/storage.py` 384、`core/summarizer.py` 416、`core/notifier.py` 879、`core/scheduler.py` 484；`tests/test_e2e_acceptance.py` 2214；`tests/test_storage_fresh_init.py` 111；`README.md` 576（验收后补充项目讲解 PDF 章节与渠道占位提示）。

---

## 2. 验收命令与真实结果

> 所有命令均在项目根目录执行，运行前设置 `$env:PYTHONIOENCODING='utf-8'`。测试与本地探针全部离线、使用临时 SQLite；真实网络命令仅用于第 6 节冒烟。

| # | 命令 | 真实结果 |
| --- | --- | --- |
| 1 | `python --version` / `python -m pip --version` | `Python 3.13.15`；`pip 26.2.1 from C:\Python313\Lib\site-packages\pip`（全局环境，无虚拟环境） |
| 2 | `python -m pip install -r requirements.txt --disable-pip-version-check` | **exit 0**；全部 `Requirement already satisfied`（含 `streamlit>=1.56` → 已装 1.68.0）；无 ERROR |
| 3 | `python -m pytest -q`（最终冻结状态） | **`231 passed in 38.85s`**（墙钟 41.0s，exit 0；无警告汇总、无跳过、无失败） |
| 4 | `python -m pytest tests/test_e2e_acceptance.py -q` | **`22 passed in 15.01s`**（独立验收测试，见第 5 节） |
| 5 | `python -m pytest tests/test_storage_fresh_init.py -q`（含在全量中） | 3 passed（lead 新增的 P2-2 回归用例，见第 8 节） |
| 6 | `python main.py --check`（真实项目，最终状态） | exit 0，`1.83s`；输出配置摘要、3 个目标、配置缺失提示、`[检查] ... 未执行抓取`；**DB 未变**（`24576B`、mtime `02:13:03`、4 条记录不变）；`logs/monitor.log` `8600 → 8666` 字节（追加 1 行 `--check 自检完成`）；该次 `--check` 退出后无 `-wal/-shm` 残留（之后 02:35:58 的只读核对查询又生成了 `-wal(0B)/-shm(32KB)` 旁路文件，见 5.1/5.4） |
| 7 | 真实网络 `python main.py --once`（临时副本，见第 6 节） | exit 0，`32.7s`；3/3 目标成功入库；降级摘要；推送全部 `skipped`；无 Traceback；临时库 3 条记录 |
| 8 | `streamlit run app.py --server.headless true --server.port <空闲端口> --browser.gatherUsageStats false`（真实项目，无头 Edge 验证，见第 6 节） | health `ok`；`GET /` HTTP 200（7863B）；页面标题与指标 `3/3/4/0` 正常；无 traceback；控制台/页面错误 0；停止后端口不可达 |
| 9 | 独立静态扫描：TODO/FIXME/占位、密钥模式、日志错误、`.gitignore` 覆盖 | 见第 7 节（无 TODO/FIXME/占位实现；无真实密钥；真实日志无 ERROR/Traceback） |
| 10 | 独立并发/锁探针（不依赖 lead 的回归测试） | 全新库 8 线程 `init_db` **0/12 轮失败**；8 线程 `save_record` 同内容 **0/12 轮失败且每轮仅 1 条成功**；4 进程 × 10 轮 **0 轮失败且每轮仅 1 条记录**；详见第 8 节 P2-2 |

**各测试文件用例数（collected，合计 231）**：

| 测试文件 | 用例数 | 说明 |
| --- | ---: | --- |
| `tests/test_config.py` | 28 | 配置/目标/YAML（既有） |
| `tests/test_fetcher.py` | 40 | 抓取/编码/重试（既有） |
| `tests/test_parser.py` | 18 | 解析/选择器/回退（既有） |
| `tests/test_storage.py` | 11 | 存储/哈希/并发/WAL（既有） |
| `tests/test_storage_fresh_init.py` | 3 | **新增**：全新库并发初始化回归（P2-2） |
| `tests/test_summarizer.py` | 25 | 摘要/重试/降级（既有） |
| `tests/test_notifier.py` | 35 | 四渠道/邮件 MIME/脱敏（既有） |
| `tests/test_scheduler.py` | 18 | 流水线/调度（既有） |
| `tests/test_main.py` | 8 | CLI（既有） |
| `tests/test_app.py` | 23 | UI 纯函数与 AppTest（既有） |
| `tests/test_e2e_acceptance.py` | **22** | **独立验收（本 verifier 编写）** |
| **合计** | **231** | `231 passed in 38.85s` |

> 说明：早期基线（集成收尾修改前）为 `206 passed in 26.50s`；`231 = 206 既有 + 3 新增回归 + 22 独立验收`。README 在验收过程中已同步为 230 / 21；verifier 在收尾时又新增了第 22 个用例（AppTest 目标管理：添加/暂停/删除），**交付时 README 的计数应同步为 231 / 22**（见第 8 节观察项）。

---

## 3. 需求逐项对照

状态图例：**通过** / **部分通过** / **不通过** / **需用户填密钥**。

### 3.1 原始提示词「一、运行环境与硬性约束」

| 要求 | 状态 | 验收依据 |
| --- | --- | --- |
| Windows、Python 3.13、全局环境、不创建虚拟环境 | 通过 | 实测 Windows + Python 3.13.15 + 全局 `C:\Python313\Lib\site-packages`；项目内无 venv 目录 |
| 大模型 OpenAI 兼容接口，base_url/api_key/model 全部 `.env` 配置，兼容 DeepSeek/智谱/硅基流动 | 通过（真实调用需密钥） | `config.py` 的 `llm_base_url/llm_api_key/llm_model`；`summarizer.py` 用 `OpenAI(base_url=..., api_key=..., timeout=..., max_retries=0)`；本地 `/v1/chat/completions` Mock 验证请求体（模型名、messages、temperature、max_tokens）与摘要入库；真实厂商调用需用户填 `.env` |
| 零成本：SQLite（标准库）、smtplib（标准库）、免费 webhook（企业微信/Server酱/PushPlus） | 通过 | `storage.py` 用 `sqlite3`；`notifier.py` 用 `smtplib` + `email.mime`；三个 HTTP 渠道均为免费 webhook；无付费服务/无额外付费依赖 |
| 所有代码中文注释；网络、解析、推送异常处理与失败降级；单条任务报错不崩溃 | 通过 | 全模块中文 docstring/注释；`fetcher` 异常转换与重试；`parser` 永不抛异常；`summarizer` 失败降级；`notifier` 逐渠道隔离；`scheduler.run_once` 外层兜底；E2E 容错用例（404/连接失败/选择器失效/空正文/非法 YAML/LLM 500/连接失败/401）全部通过 |
| 不允许占位符、TODO、省略号或「略」 | 通过 | 扫描 `config.py/main.py/app.py/core/*.py/monitors.yaml/.env.example`：无 TODO/FIXME/XXX/HACK/NotImplemented/待实现/待补充/省略实现；`app.py` 中 `placeholder=` 为 Streamlit 输入框占位提示参数，`.env.example` 的 `sk-xxxx`、`SCTxxxx` 为文档示例值，`EMPTY_CONTENT_PLACEHOLDER` 为降级摘要占位文案，均非未完成代码 |

### 3.2 原始提示词「二、项目必须实现的功能」

| # | 要求 | 状态 | 验收依据（测试/证据） |
| --- | --- | --- | --- |
| 1 | 定时采集多个指定网页（招聘、新闻、商品价格、公告等），CSS 选择器定位标题与正文 | 通过 | `monitors.yaml` 3 个目标（招聘/新闻/消费）；`fetcher` + `parser` 按 `title_selector`/`content_selector` 提取；E2E 本地招聘页/新闻页实测标题、正文精确匹配独立期望值；真实网络 3/3 成功（python.org/jobs、chinanews、smzdm） |
| 2 | 内容去重：哈希存入 SQLite，只对更新内容做后续处理，重复内容不重复推送 | 通过 | **独立重算 SHA-256** 校验：`sha256(normalize(title) + "\n" + normalize(content))`（空白折叠，URL 不参与哈希；去重键 `(url, content_hash)`，`storage.py:51` 唯一约束）；E2E 第二轮重复内容：不调用模型、不推送、不新增记录（`duplicate`）；内容变化后新增记录并再次推送；真实 `--once` 第二轮（lead 记录）命中 2 条去重、1 条真实变化新增 |
| 3 | 大模型生成中文摘要，包含标题、核心要点、原文链接 | 通过（真实模型需密钥） | `summarizer.py:33` 提示词与原始提示词逐字一致；`_postprocess_summary` 缺标题/链接时补齐；Mock 摘要入库并全渠道推送；降级摘要含“标题 + 正文前 200 字 + 原文链接”；真实模型输出长度/服从度需用户验证 |
| 4 | 多渠道推送：邮箱（SMTP）、企业微信群机器人、Server酱、PushPlus，可按目标选择渠道 | 通过（真实发送需密钥） | E2E 四渠道全通：假 `smtplib.SMTP_SSL` 捕获真实 MIME 邮件（主题 RFC2047、纯文本+HTML、收件人、登录、SSL 上下文、quit/close），三个 HTTP 渠道本地 Mock 校验 URL/方法/载荷/成功码；`notify=None` 跟随全局、显式列表按目标选择、`notify: []` 只入库；真实送达需用户填 `.env` |
| 5 | 定时调度：每个目标独立间隔、常驻运行、启动立即执行一次 | 通过 | `MonitorScheduler` 为每个启用目标注册独立 `IntervalTrigger`（E2E 检查 7 分钟/3 分钟、暂停目标不注册、`next_run_time≈now`）；**真实启动线程**：`run_on_startup=True` 在 30 分钟间隔远未到期前立即抓取/摘要/入库/推送并保持常驻，关闭后线程退出；`run_on_startup=False` 启动 1.5s 内不抓取；`--once` 立即执行；`--skip-startup-run` 与 `--target` 支持（`main.py`） |
| 6 | 完整日志：记录抓取、去重、摘要、推送各环节，异常可追溯 | 通过 | `config.setup_logging` 同时输出控制台 + 5MB×3 轮转文件 `logs/monitor.log`；E2E `caplog` 断言“开始抓取/抓取成功/解析完成/AI 摘要生成成功/新记录已入库/推送完成/内容未变化（hash）/跳过摘要与推送”各环节均出现；真实 `--once` 日志与 `logs/monitor.log` 可见完整链路；真实日志无 ERROR/Traceback |
| 7 | Streamlit 管理界面：目标列表、抓取历史、手动触发、添加/暂停目标 | 通过 | 真实浏览器：指标 `3/3/4/0`、目标表 3 行、历史表 4 行、立即抓取/抓取历史/目标管理区域均正常；**AppTest 独立验收 4 项**：页面渲染 + 不可信文本保持纯文本、点击「开始抓取」走真实流水线并刷新、空状态友好、通过页面完成添加→暂停→删除并实时改写 `monitors.yaml`；既有 `tests/test_app.py` 23 项补充覆盖表单校验/错误隔离/二次确认等 |

### 3.3 原始提示词「五、各文件实现要求」

| 文件 | 状态 | 验收说明 |
| --- | --- | --- |
| `config.py` | 通过 | dotenv + PyYAML；`Settings` 含 LLM/SMTP/四渠道/抓取/运行配置；`BASE_DIR/DATA_DIR/DB_PATH` 常量与导入时自动建目录（`config.py:40`）；`settings` 全局与 `load_monitors()`；`check()` 返回缺失项（`config.py:351`）；`MonitorTarget` 输入校验（`config.py:440`）；YAML 原子写（`config.py:679`，临时文件 + fsync + `os.replace`，失败时原文件不变、临时文件清理，E2E 实测）；增/改/删目标；无密钥的 `describe()` |
| `monitors.yaml` | 通过 | 3 个示例目标（Python 官方招聘 / 中国新闻网滚动新闻 / 什么值得买消费精选），字段含 `name/url/title_selector/content_selector/interval_minutes/enabled/notify`；中文注释说明；3 个真实页面已实际抓取成功（验收时点） |
| `core/fetcher.py` | 通过 | requests GET、真实浏览器 UA + Accept/Accept-Language、超时/自定义头、默认 3 次重试（4 次尝试）+ 指数退避 + `Retry-After` 上限、200 才成功、404 等 4xx 不重试、429/5xx 重试、超时/连接错误分类异常、超限中止；中文编码识别（header/meta/UTF-8/GB18030/apparent）；E2E：404 只请求 1 次且不摘要/不推送/不入库；连接失败重试耗尽返回 failed 且不崩溃 |
| `core/parser.py` | 通过 | BeautifulSoup(lxml)；`parse(html, url, title_selector, content_selector)` 仅返回三键；移除 script/style/noscript/template/iframe/svg/canvas 与注释；空选择器回退 `<title>`/`<body>`（清理 nav/header/footer/aside/form/menu）；非法 CSS `h1[` 与失效选择器均 warning 并回退；独立期望正文逐字符匹配；E2E 验证噪声不进入提示词 |
| `core/storage.py` | 通过（P2-2 修复后） | sqlite3；`records` 表与 `UNIQUE(url, content_hash)`（`storage.py:51`）、索引、`compute_content_hash`（SHA-256）、`init_db/is_seen/save_record/list_records/list_targets/count_records`；上下文管理器 commit/rollback/close；WAL + `busy_timeout=30000` + `timeout=30`；并发唯一约束（E2E 全新库 8 线程 × 6 轮 + run_once 6 线程：仅 1 条成功、仅 1 次推送）；`_INIT_LOCK` + `_enable_wal` 修复首次并发初始化竞态（见第 8 节） |
| `core/summarizer.py` | 通过（真实模型需密钥） | 提示词与原始要求逐字一致；`OpenAI` 兼容调用；仅重试超时/连接/限流/5xx，401/403/400 不重试；空响应重试；正文超长截断并附提示；Client `close()`；降级摘要 200 字；E2E：500 重试 3 次后降级并推送；401 只请求 1 次后降级并推送；连接失败重试后降级并推送；降级文本与独立推导完全一致且正文 ≤200 字 |
| `core/notifier.py` | 通过（真实发送需密钥） | `send(message, channels=None, subject=None)` 统一入口；email（SMTP_SSL/STARTTLS、MIME multipart/alternative、RFC2047 中文主题、多收件人、拒绝收件人判失败）；企业微信 markdown（4096 字节安全截断、`errcode==0` 才成功）；Server酱 `/{SendKey}.send` 表单（标题 ≤32 字符、`code==0`）；PushPlus JSON（`code==200`、`template`、`topic` 非空才带）；渠道独立 try/except；`_safe_detail` 脱敏；E2E：四渠道全通；企业微信错误回显 key 被替换为 `***`；PushPlus HTTP 500 仅影响自身；日志/DB/CLI 输出无任何假密钥 |
| `core/scheduler.py` | 通过 | `BlockingScheduler` + 每目标 `IntervalTrigger`；`run_once(target)` / `run_all_once`：抓取→解析→哈希去重→摘要→入库→推送；单目标异常隔离；`max_instances=1`、`coalesce=True`、`misfire_grace_time`；启动即执行（`next_run_time=now`）；无启用目标时 `ConfigError`；真实线程启动行为见 3.2 #5 |
| `main.py` | 通过 | 初始化 DB、加载目标、打印无密钥配置摘要、启动调度；`--once`/`--target`/`--skip-startup-run`/`--check`；配置缺失与非法 YAML 明确提示、返回码 1；单目标失败隔离且进程正常退出（见 3.2、第 5 节 CLI 用例） |
| `app.py` | 通过 | Streamlit 管理界面：侧边栏系统状态（模型/接口/Key 是否配置、渠道、路径、`.env` 提示、配置检查、刷新）；顶部 4 指标；立即抓取（全部启用/单目标、结果卡片、spinner、rerun 刷新、可关闭）；监控目标表（名称/URL/间隔/状态/渠道/最近抓取/记录数，合并 DB 孤儿目标）；抓取历史（目标筛选、条数、时间本地化、pandas/dataframe）；目标管理（添加/暂停启用/删除 + 二次确认）；配置/文件错误转中文提示；唯一 `unsafe_allow_html` 为静态 CSS（`app.py:530`）；AppTest + 真实浏览器双重验证 |
| `.env.example` | 通过 | 含 `LLM_BASE_URL/LLM_API_KEY/LLM_MODEL`、`SMTP_HOST/PORT/USER/PASSWORD/EMAIL_TO`、`WECHAT_WORK_WEBHOOK`、`SERVERCHAN_KEY`、`PUSHPLUS_TOKEN` 等，全部中文注释与示例值，密钥留占位 |
| `.gitignore` | 通过 | 覆盖 `.env`（保留 `.env.example`）、`data/*.db`、`data/*.db-*`、`logs/`、`*.log`、`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、`.ruff_cache/`、`.mypy_cache/`、`.venv/`、`venv/`、`env/`。注：项目不是 git 仓库，无法用 `git status` 验证忽略效果，仅按文件内容逐条核对 |
| `README.md` | 通过 | 具备项目简介、Mermaid 架构图、目录结构、零成本渠道申请（企业微信群机器人逐步指南为重点）、依赖安装、`.env` 与 `monitors.yaml` 教程、启动命令、常见问题、已知限制；诚实标注“真实第三方发送需密钥”；`docs/images/README.md` 区分演示数据截图与真实运行截图；README 的测试计数已由 lead 同步为 **231 / 22**（见第 11 节交付记录） |

### 3.4 原始提示词「生成后的验证清单」逐项

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 目录结构与要求一致，core 下 7 个模块齐全 | 通过 | 根目录 8 个交付文件齐全 + `core/`（`__init__` + 6 模块）+ `data/.gitkeep` + `tests/` + `docs/`；详见第 7.1 节 |
| 每个文件代码完整，无省略号、TODO、占位符 | 通过 | 见 3.1 扫描；仅有 UI `placeholder=` 参数、示例占位值与降级占位文案 |
| `.env` 已按模板填好大模型和至少一个推送渠道 | **需用户填密钥** | 项目不含 `.env`（符合安全约定）；`.env.example` 模板与申请教程齐备；本地 Mock 已等价验证完整功能；真实密钥需用户自行填写 |
| `monitors.yaml` 配置了 3 个可访问的目标网页 | 通过（验收时点） | 3 个目标在 2026-12-16 02:28–02:29 真实网络抓取成功；站点结构可能随改版变化 |
| `pip install -r requirements.txt` 无报错 | 通过 | exit 0，依赖全部已满足（已含 `streamlit>=1.56` 新约束） |
| `python main.py --once` 能完成抓取并收到推送 | **抓取通过；真实推送需用户填密钥** | 真实 `--once`（临时副本）3/3 抓取入库成功；因无 `.env`，降级摘要且四渠道 `skipped`；四渠道真实发送链路用本地 Mock + 假 SMTP 等价验证；真实收件/收消息需配置真实渠道后执行 |
| 再次执行不产生重复推送（哈希去重生效） | 通过 | E2E 第二轮本地验证 + CLI `--once` 第二轮：模型/推送/记录均不增加；lead 真实第二轮命中 2 条去重；并发唯一约束另有测试 |
| 故意填一个错误 URL，程序不崩溃，日志有错误记录 | 通过 | E2E 404 用例（failed、无 Traceback、不摘要/不推送/不入库、日志“不可重试”“抓取失败…404”）；CLI 中 404 目标与正常目标同轮执行，进程 exit 0；真实 `--once` 未触发（3 目标均正常） |
| `streamlit run app.py` 能看到监控目标和历史记录 | 通过 | 真实启动 + 无头 Edge：标题、指标 3/3/4/0、目标表 3 行、历史表 4 行；AppTest 验证 |
| 大模型接口故障时使用正文截断降级，流程不中断 | 通过 | 500 重试后降级、401 不重试降级、连接失败降级，均继续入库并推送；真实无 `.env` 场景也走降级（真实 `--once` 摘要长度 278/287/246 字符） |

---

## 4. 独立验收测试覆盖（`tests/test_e2e_acceptance.py`，22 个用例）

设计原则：**不复刻既有测试**；走真实 `fetcher → parser → storage → summarizer → notifier → scheduler`（仅把外部服务替换为本地等价实现）；全部离线；临时 DB / YAML / `.env` / 日志；**不写项目交付数据**（模块级 autouse fixture 在测试前后对项目 `data/monitor.db`、`monitors.yaml`、`logs/monitor.log` 做大小 + mtime + SHA-256 指纹比对，必须完全一致）。

| # | 用例 | 覆盖点 / 独立断言 |
| --- | --- | --- |
| 1 | `test_full_chain_recruit_and_news_pages_dedup_and_change` | 本地招聘页 + 新闻页全链路；**独立重算** SHA-256 与降级/摘要文本；四渠道（招聘 `notify=None` 全渠道、新闻显式 `wechat_work+pushplus`）；MIME 邮件解码校验、微信 markdown/4096B、Server酱表单、PushPlus JSON；第三轮内容变化新增记录/摘要/推送；日志各环节；密钥不落日志/DB |
| 2 | `test_channel_failure_is_isolated_and_secret_is_redacted` | 四渠道先全通；再令企业微信返回带 key 的 `errcode=93000`、PushPlus HTTP 500：邮件与 Server酱仍 `sent`、记录仍入库、错误 detail 中 key 变为 `***`、日志无密钥 |
| 3 | `test_llm_500_retries_then_degrades_and_still_pushes` | LLM 500：首次 + 2 次重试 = 3 次请求；降级摘要 = 独立推导（正文 ≤200 字）；仍推送两渠道并入库 |
| 4 | `test_llm_connection_failure_degrades_and_still_pushes` | LLM 指向未监听本地端口（连接超时/失败）：重试后降级、入库、推送；不崩溃 |
| 5 | `test_llm_401_is_not_retried_and_degrades` | 401 只请求 1 次（即使 `LLM_MAX_RETRIES=3`），立即降级并推送；日志含“不可重试错误，立即停止” |
| 6 | `test_404_fails_fast_without_summary_push_or_record` | 404 即使 `HTTP_MAX_RETRIES=3` 也只请求 1 次；`failed`、无模型/推送/记录；日志“不可重试” |
| 7 | `test_unreachable_target_url_is_isolated` | 目标站点连接失败：按配置重试（第 2/2 次尝试、重试耗尽）、`failed`、无模型/推送/记录、不崩溃 |
| 8 | `test_selector_failure_falls_back_and_empty_content_is_skipped` | 非法 CSS `h1[` → 回退 `<title>`；失效内容选择器 → 回退 `<body>` 并清理 nav/script/footer；直接校验 `parser.parse` 精确输出；空正文目标 `skipped` 且不摘要/不推送/不入库；暂停目标不抓取 |
| 9 | `test_invalid_yaml_reports_error_and_invalid_entries_are_skipped` | 非法 YAML：`load_monitors` 抛 `ConfigError`、CLI 返回 1、无 Traceback；逐条校验：非法 URL/重名/非正间隔被跳过且记录警告，合法目标照常执行；CLI exit 0 |
| 10 | `test_config_validation_and_atomic_yaml_write` | 13 类非法目标输入被拒；未知字段忽略并警告；YAML 保存/回读（注释头、整数/小数间隔、notify/headers）；增/暂停/删除与重复/不存在错误；**原子写失败注入**（`os.replace` 抛错）→ 原文件字节不变、无临时文件残留、仍可回读 |
| 11 | `test_settings_check_and_describe_never_expose_secrets` | 完整配置 `check()==[]`、四渠道识别、收件人拆分；`describe()` 不含任何密钥；空配置/半配置 SMTP 的缺失提示 |
| 12 | `test_concurrent_save_same_content_only_one_record` | **全新数据库**、8 线程同时首次 `save_record`（不预初始化）× 6 轮：无 `database is locked`、每轮恰 1 条成功、7 个 `None`、最终 WAL、重复保存被唯一约束拦截 |
| 13 | `test_concurrent_run_once_pushes_once_and_saves_once` | 6 线程并发 `run_once` 同一目标：恰 1 个 `updated`、其余 `duplicate`；仅 1 条记录、仅 1 次推送；模型调用 1..6 次（允许并发重复调用模型，但记录/推送唯一） |
| 14 | `test_scheduler_registers_only_enabled_targets_and_sets_immediate_run` | 仅启用目标注册；job id `monitor:<name>`；7/3 分钟 IntervalTrigger；`next_run_time≈now`；`max_instances=1`、`coalesce=True`；重复注册幂等；`run_on_startup=False` 时 `trigger.get_next_fire_time` 在 8–12 分钟后 |
| 15 | `test_scheduler_start_runs_immediately_when_run_on_startup` | **真实启动 `BlockingScheduler` 线程**（30 分钟间隔）：立即抓取→摘要→入库→微信推送（远早于间隔，断言 <10s）；线程保持常驻；`shutdown()` 后线程退出无残留 |
| 16 | `test_scheduler_skip_startup_waits_for_interval` | 真实线程 + `run_on_startup=False`：启动 1.5s 内无抓取/无记录/无请求；关闭后线程退出 |
| 17 | `test_scheduler_without_enabled_targets_raises_config_error` | 全暂停：不注册任务；`start()` 抛 `ConfigError`（“没有启用”） |
| 18 | `test_main_cli_check_once_dedup_change_with_temp_db_and_yaml` | 临时 DB/YAML 下调用 `main.main()`：`--check` 不抓取/不模型/不推送/无记录、输出无密钥；`--once` 2 成功 + 1 个 404 失败、exit 0、无 Traceback；第二轮全去重不推送；新闻内容变化后新增 1 条并补发；各渠道请求计数精确；输出/日志无密钥 |
| 19 | `test_streamlit_page_renders_targets_history_and_keeps_untrusted_text_plain` | AppTest 真实 `app.py`：标题、指标 2/1/2/0、目标表字段/顺序/渠道说明、历史表；`<img onerror>`/`<script>` 以纯文本保留在表格数据中且**不出现在任何 Markdown/HTML 渲染元素**；`.env` 与配置缺失提示；三个页签 |
| 20 | `test_streamlit_manual_run_triggers_real_pipeline` | AppTest 点击「开始抓取」：真实 `scheduler.run_once` 走抓取→解析→摘要→入库→微信推送；结果面板显示“已更新/目标/标题/推送已发送”；指标与历史表即时刷新 |
| 21 | `test_streamlit_empty_state_is_friendly_and_error_free` | 无目标/无历史：指标全 0、无 dataframe、`info` 含“还没有/暂无抓取历史”、无异常 |
| 22 | `test_streamlit_target_management_add_pause_delete` | AppTest 表单：添加（写入临时 YAML、成功提示、表格出现）→ 暂停（`enabled=False`、表格“暂停”）→ 删除（二次确认、YAML 清空、成功提示、表格不再渲染）；全程无异常 |

运行结果：**`22 passed in 15.01s`**。慢用例：LLM 连接失败 2.07s（本机对未监听端口为连接超时，2 次尝试）、目标连接失败 2.05s、AppTest 渲染 1.89s、跳过启动执行 1.53s、并发保存 0.68s。

---

## 5. 真实环境冒烟结果

> 关键原则：**不夸大**。真实网络只验证了“抓取/解析/降级摘要/入库”；由于项目没有 `.env`/真实密钥，本次**没有**真实发送任何邮件/企业微信/Server酱/PushPlus 消息，也**没有**真实调用大模型。真实第三方发送与真实模型由本地 Mock 等价验证（第 4 节）。

### 5.1 `python main.py --check`（真实项目，最终代码）

- 结果：**exit 0，1.83s**；输出配置摘要：3 个目标（3 启用）、大模型未配置（降级）、推送渠道未配置（仅入库）、`[检查] 配置、监控目标与数据库均已通过基础检查，未执行抓取。`
- 副作用实测：
  - `data/monitor.db`：大小 `24576B`、mtime `02:13:03.581`、4 条记录（id 1–4）**前后完全一致**；未新增/修改记录；进程退出后无 `-wal/-shm` 残留。
  - `logs/monitor.log`：`8600 → 8666` 字节，仅追加 1 行 `2026-12-16 02:33:40 | INFO | __main__ | --check 自检完成`。
  - 验收期间共执行 2 次 `--check`（02:25:42、02:33:40），日志共追加 2 行（8534 → 8666 字节）；均未改动数据库数据。
  - 验收收尾时（02:35:58）verifier 用只读方式查询 DB 记录，SQLite 为此生成了 `data/monitor.db-wal`（0 字节）与 `data/monitor.db-shm`（32768 字节）两个 WAL 旁路文件；主库 `data/monitor.db` 大小/mtime/记录数仍不变。旁路文件已被 `.gitignore` 的 `data/*.db-*` 覆盖，交付前随 DB 一并清理即可。

### 5.2 真实网络 `python main.py --once`（临时副本，最终代码）

- 隔离方式：将 `config.py`、`main.py`、`monitors.yaml`、`core/` 复制到 `%TEMP%\webmonitor_verifier_smoke2_20261216-022856`（**不含** `.env`、项目 `data/`、`logs/`），在该副本内执行；项目 `data/monitor.db` 不被触碰。
- 结果：**exit 0，32.7s**，`本轮完成：已更新 3 个`；无 Traceback、无 ERROR。逐目标：

| 目标 | 真实页面结果 | 耗时 | 摘要 | 推送 |
| --- | --- | ---: | --- | --- |
| Python 官方招聘 | 抓取成功（HTML 60560 字符）；标题 `21 jobs on the Python Job Board`，正文 3697 字符 | 28840 ms | 降级（无 `.env`），278 字符 | 4 渠道 `skipped` |
| 中国新闻网滚动新闻 | 抓取成功（HTML 83592 字符）；标题 `滚动新闻-中国新闻网-梳理天下新闻`，正文 4212 字符 | 757 ms | 降级，287 字符 | 4 渠道 `skipped` |
| 什么值得买消费精选 | 抓取成功（HTML 146484 字符）；标题 `什么值得买`，正文 696 字符 | 959 ms | 降级，246 字符 | 4 渠道 `skipped` |

- 临时库（`%TEMP%\...\data\monitor.db`）3 条记录，哈希前缀 `d2bbc865f606` / `6226cd9cce11` / `f74c87271acd`，与项目真实运行 DB 的对应记录一致；说明同一页面内容在不同环境可复现同一去重哈希。
- 说明：本次运行环境无 `.env`，因此按设计走“降级摘要 + 仅入库不推送”；`python.org` 本次耗时约 28.8s（真实海外网络波动；lead 的真实运行日志中曾有读超时重试后成功记录）。**未真实调用大模型、未真实发送推送。**
- 备注：另一份更早的临时副本冒烟（02:18:36 复制、含当前 `main.py`/`scheduler`/`summarizer`、`config.py` 仅早于目录创建改动）结果同为 exit 0、3/3 成功（30.5s，python.org 27235ms）；以 02:28:56 的最终副本结果为准。

### 5.3 Streamlit 真实启动（真实项目 + 无头 Edge）

- 启动：`python -m streamlit run app.py --server.headless true --server.port 58766 --browser.gatherUsageStats false`（端口随机取空闲，工作目录=项目根；实际使用项目真实 `monitors.yaml` 与 `data/monitor.db`，只读页面，不点击任何写操作按钮）。
- 服务端：`/_stcore/health` → `ok`；`GET /` → **HTTP 200**（7863 字节）；uvicorn 启动日志正常；停止后健康检查不可达（已清理，无残留进程/端口）。
- 无头 Edge（Playwright 1.66.0）实测：
  - `page_title = 网页监控 + AI 摘要推送`；页面含标题、`立即抓取`、`抓取历史`、`目标管理`；
  - 指标文本：`监控目标数 = 3`、`启用中 = 3`、`历史记录数 = 4`、`已配置推送渠道 = 0`（与真实 DB/YAML 一致）；
  - 页面含 `未找到 .env` 提示（降级模式，符合实际）；
  - `Traceback` 文本：无；`console_errors = []`；`page_errors = []`；
  - 目标表 3 行（3 个真实目标）、历史表 4 行（4 条真实记录，含 02:11–02:13 的三条与 02:13:03 新增的“什么值得买”）已通过截图人工核对（见下）；
  - **说明**：`st.dataframe` 由 Streamlit 的 glide-data-grid 渲染在 canvas 上，`inner_text` 取不到单元格文本，因此表格内容以截图 + 指标 + 服务端日志核对（`canvas_count=10`，截图可见两表数据）。
- 页面加载未改动项目 DB/日志：加载前后 `data/monitor.db`（`24576B`，mtime `02:13:03`）与 `logs/monitor.log`（`8666B`，mtime `02:33:40`）均不变。
- 截图：`docs/images/dashboard-live.png` 为 lead 真实启动截图；本次验收截图保存在 `%TEMP%\verifier_streamlit_smoke\page2.png`（未写入项目，避免与既有交付截图混淆）。

### 5.4 验收时项目中的真实运行数据（与交付状态的区别）

- 验收时项目内存在 lead 真实联网运行产生并保留的验证数据：
  - `data/monitor.db`：4 条记录（id 1 `Python 官方招聘` 02:11:25；id 2 `中国新闻网滚动新闻` 02:11:26；id 3 `什么值得买消费精选` 02:11:26；id 4 `什么值得买消费精选` 02:13:03）；
  - `logs/real-run-1.txt`（02:11:26）、`logs/real-run-2.txt`（02:13:03）、`logs/monitor.log`（含真实运行与两次 `--check` 追加行）；
  - `data/monitor.db-wal`（0B）/`data/monitor.db-shm`（32KB）：验收收尾只读查询产生的 SQLite WAL 旁路文件（02:35:58）。
- **这些是验收时的真实运行证据，不是测试伪造数据**；本 verifier 未修改/删除它们（`--check` 仅追加日志行；DB 数据未变）。
- **交付前由 lead 清理（已执行）**：`data/monitor.db`（及 `-wal/-shm` 旁路文件）、`logs/`、`__pycache__/`、`.pytest_cache/`、`.ruff_cache/` 等运行产物已清理，使交付目录符合 README“本仓库不包含 `.env`、真实密钥、运行日志或数据库文件”的说明；`data/.gitkeep`、`docs/images/` 截图与 `docs/verification.md` 保留（见第 11 节交付记录）。

---

## 6. 静态审查结果

### 6.1 目录/文件完整性

- 根目录：`main.py`、`app.py`、`config.py`、`monitors.yaml`、`requirements.txt`、`.env.example`、`.gitignore`、`README.md` —— 与原始提示词目录结构一致（README 在验收期间补齐）。
- `core/`：`__init__.py`、`fetcher.py`、`parser.py`、`storage.py`、`summarizer.py`、`notifier.py`、`scheduler.py` —— 6 个业务模块 + 包初始化齐全。
- `data/.gitkeep`；`tests/`（11 个测试文件 + `mock_services.py` + `__init__.py`）；`docs/images/`（4 张截图 + `README.md`，其中 `dashboard-overview-pdf.png` 为 PDF 用脱敏版）；`docs/pdf-src/` 与项目讲解 PDF 为验收后新增文档；`docs/verification.md`（本报告）；`logs/` 为运行产物（gitignore 忽略）。
- 无缺失交付文件；运行时缓存目录（`__pycache__`、`.pytest_cache`、`.ruff_cache`）已被 `.gitignore` 覆盖，交付前可清理。

### 6.2 完整性与代码风格

- TODO/FIXME/XXX/HACK/NotImplemented/待实现/待补充/省略实现扫描：**未发现**。
- 裸 `pass` 仅 3 处：`config.py:494`（`notify is None` 分支显式空操作）、`config.py:802/810`（`reconfigure`/`logging` 极端环境兜底），均非未完成代码。
- 全模块中文模块 docstring、函数 docstring、关键行内注释；无英文占位/残句。
- 未发现语法错误（`python -m pytest` 全量导入通过；AppTest/真实启动均成功）。

### 6.3 异常隔离

- `scheduler.run_once` 将参数解析、`init_db`、`_run_target` 全部纳入 try/except，最外层兜底返回 `failed` `RunResult`，不向调度线程/Streamlit 抛异常（`core/scheduler.py:300`）。
- `_run_target` 对抓取、解析、去重、摘要、入库、推送逐段隔离；推送阶段再包一层 try/except（`core/scheduler.py:136`）。
- `parser.parse` 永不抛异常（含非法 CSS/异常输入）；`summarizer.summarize` 永不抛异常（最终降级）；`notifier.send` 逐渠道独立 try/except 且最外层兜底（`core/notifier.py:817`）；`fetcher` 把 requests 异常转换为本模块 `Fetch*` 异常。
- `main.main`：DB 初始化失败 → 返回 1 并提示；YAML 错误 → 返回 1；单目标运行失败 → 隔离且 exit 0（设计说明：便于 Windows 任务计划程序按固定频率继续巡检，见 `main.py:248-250`）。
- `app.py`：配置错误 → 中文提示；手动抓取阶段最外层 try/except 转为失败结果行；添加/暂停/删除均捕获 `ConfigError` 与通用异常。
- 实测：第 4 节用例 2–9、13、18 覆盖并全部通过。

### 6.4 密钥/日志脱敏

- `.env` 不存在；`.env.example` 中 `sk-xxxxxxxx...`、`SCTxxxx...`、`your_*` 为占位示例；README 仅示例 `key=xxxxxxxx-xxxx-xxxx`；源码/日志/DB 未发现真实 key。
- `Settings.describe()` 只输出“已配置/未配置”，不输出明文；`main._print_config_summary` 仅打印模型/base_url/“Key 已配置”；`app.py` 侧边栏显示“API Key：已配置（不显示明文）”或未配置。
- `notifier._safe_detail` 对 `SMTP_PASSWORD`、Server酱 key/完整 URL、PushPlus token、企业微信 webhook/key 的原文与 URL 编码形式替换为 `***`，并截断 detail；`_post_and_parse_json` 在 HTTP 非 200/非 JSON/非对象时只把响应片段经脱敏后放入 detail；日志只记录渠道结果摘要。
- 独立验证：E2E 用例 1/2/18 断言假密钥（LLM key、SMTP 密码、ServerChan key、PushPlus token、企业微信 key）不出现在日志文本、SQLite 记录、`--check`/`--once` 标准输出；用例 2 让企业微信错误回显 key，断言 detail 中为 `***` 且不含原 key。
- 真实日志/DB 扫描：`logs/monitor.log`、`real-run-1.txt`、`real-run-2.txt` 无 ERROR/Traceback，无密钥（验收时无 `.env`，不存在真实密钥外泄面）。

### 6.5 SQLite 唯一约束与并发

- `records` 表 `UNIQUE (url, content_hash)`（`core/storage.py:51`）；`save_record` 捕获 `IntegrityError` 返回 `None`（不抛异常）；`init_db` 幂等建表/索引。
- 每个公开函数先 `init_db`，连接由 `_connect` 上下文管理（成功 commit、异常 rollback、finally close）；`timeout=30`、`PRAGMA busy_timeout=30000`、WAL。
- 并发验证（修复后，见第 8 节 P2-2）：全新库 8 线程同内容保存仅 1 条成功且无锁错误；6 线程 `run_once` 仅 1 条记录/1 次推送。
- 残余限制：外部进程**长期持有未提交写事务**（> 约 30s）时，SQLite 忙等待耗尽后会抛 `OperationalError: database is locked`（实测 34.52s）；这是 SQLite 对长事务的标准行为，README FAQ 已提示避免长事务；非本次修复的短竞争问题。

### 6.6 YAML 原子写与输入校验

- `save_monitors`（`config.py:679`）：同目录 `NamedTemporaryFile` → 写中文注释头 + `yaml.safe_dump`（`allow_unicode=True, sort_keys=False`）→ `flush` + `os.fsync` → `os.replace` 原子替换 → `finally` 清理临时文件；序列化/写入失败抛 `ConfigError`。
- E2E 用例 10：注入 `os.replace` 失败后原 YAML 字节不变、无 `.monitors-*.tmp` 残留、仍可回读；成功路径无临时文件残留。
- 输入校验：`MonitorTarget.__post_init__` 校验名称非空/无换行、URL 仅 http/https 且无空白、间隔为有限正数、`enabled` 为 bool、`notify` 仅支持渠道（字符串自动拆分/去重）、`headers` 为字符串键值；`load_monitors` 对单条非法目标/重名目标记录警告并跳过，不影响其余目标；YAML 语法错误/缺失文件抛 `ConfigError`；未知字段忽略并警告。E2E 用例 9/10 覆盖。
- 页面表单输入经同一 `MonitorTarget` 校验，失败以 `st.error` 展示且保留输入。

### 6.7 XSS / `unsafe_allow_html`

- `app.py` 中 `unsafe_allow_html=True` 仅出现在 `inject_css()` 的**静态常量** `_PAGE_CSS`（`app.py:530`），不含任何用户输入或抓取内容。
- 抓取到的标题/摘要/URL 在抓取历史中通过 `st.dataframe`（纯文本/链接列）展示；抓取结果卡片通过 `st.text` 展示目标/标题/错误/说明/推送状态（`_render_result_row`）；`st.error/success/warning/info` 仅用于固定文案或配置错误/操作提示（未启用 `unsafe_allow_html`，HTML 不执行）。
- 独立验证：AppTest 用例 19 向临时 DB 写入 `<img src=x onerror=alert(1)>` 与 `<script>alert(2)</script>`，断言它们原样保留在 DataFrame 数据中、且不出现在任何 `markdown` 元素值里；页面无异常。既有 `test_app.py` 也覆盖了结果卡片纯文本展示。
- 备注：`LinkColumn` 会把 URL 渲染为可点击链接；目标 URL 在配置入口只允许 http/https；DB 中 URL 仅来自配置或测试，不来自页面任意输入。

### 6.8 依赖版本与最低版本审计

已安装版本见第 1 节。`app.py` 使用的 Streamlit API 与引入版本：

| API | 引入版本 | 依据 |
| --- | --- | --- |
| `st.button(..., width="stretch")`、`st.dataframe(width="stretch")`、`st.form_submit_button(key=...)` | 1.49 | 1.49.0 官方文档 `st.button` 签名含 `width="content"`；1.49.0 release notes（AdvancedLayouts dataframes/button、form_submit_button key） |
| `st.code(..., wrap_lines=True)`、`st.code(width="stretch")` | ≤1.49 | 1.49.0 官方文档 `st.code` 签名含 `wrap_lines`/`width` |
| `st.columns(..., vertical_alignment=...)` | 1.36 | 1.36.0 release notes（#8568） |
| `st.metric(..., border=True)`、`st.columns(border=...)` | 1.41 | 1.41.0 release notes（#9927/#9928） |
| `st.column_config.LinkColumn(..., display_text=...)` | ≤1.49 | 1.49.0 官方文档签名含 `display_text` |
| **`st.column_config.LinkColumn(..., alignment="center")`** | **1.56** | 1.49.0/1.50.0 文档签名**无** `alignment`；1.56.0 release notes：“st.dataframe column configuration now supports an alignment parameter (#14333)” |

- 结论：`requirements.txt:17` 已改为 **`streamlit>=1.56`**（注释说明 `width="stretch"` 1.49+ 与 `LinkColumn alignment` 1.56+），README 第 134/512 行同步为 1.56；覆盖页面全部 Streamlit API。当前安装 1.68.0 实测通过。
- 其他依赖：`APScheduler>=3.10,<4`（实测 3.11.3；生产代码只使用 `BlockingScheduler/IntervalTrigger/add_job` 等 3.x 稳定 API）；`openai>=1.40`（实测 3.69.1；使用 `OpenAI(base_url/api_key/timeout/max_retries)`、`chat.completions.create`、`APITimeoutError/APIConnectionError/RateLimitError/InternalServerError/APIStatusError`、`close()`，属 1.x 稳定接口；未在恰好 1.40 上实机验证）；`pandas>=2.2`（实测 3.1.0，仅用 `pd.DataFrame(rows, columns=...)`）；`requests/beautifulsoup4/lxml/python-dotenv/PyYAML/pytest` 均为当前版本实测通过。
- 说明：本次按**文档 + 当前版本实测**核对最低版本，未实际降级安装 1.56 / 1.40 / 3.10 / 2.2 做矩阵测试；见第 8 节“未验证项”。

### 6.9 `.gitignore` 与仓库卫生

- `.gitignore` 覆盖：`.env`、`.env.*`（`!.env.example`）、`data/*.db`、`data/*.db-*`、`logs/`、`*.log`、`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、`.ruff_cache/`、`.mypy_cache/`、`.coverage`、`htmlcov/`、`.venv/`、`venv/`、`env/`、编辑器/系统文件。
- 项目当前**不是 git 仓库**（`git status` 报 not a git repository），无法通过 `git check-ignore` 验证；已按文件内容逐条核对，满足原始提示词的忽略要求并额外覆盖日志/缓存。
- 项目根存在 `__pycache__`、`.pytest_cache`、`.ruff_cache`（运行产物，均被忽略）；`data/monitor.db` 与 `logs/` 为验收时真实运行产物，交付前清理。

---

## 7. 代码审查要点补充（设计合理性）

- **先哈希去重再摘要/推送**：节省模型与推送成本，避免重复打扰；`is_seen` 之后才 `summarize`，入库在推送前（推送失败不丢记录），并发时靠唯一约束 + `save_record` 返回 `None` 兜底。
- **哈希空白折叠**：`sha256(normalize(title) + "\n" + normalize(content))`，URL 不参与哈希但参与唯一键；仅排版/空白变化不视为更新（避免页面时间戳/缩进变化误报）；标题与正文以换行分隔避免边界碰撞。E2E 按该约定独立重算校验。
- **编码识别**：header 显式编码 → UTF-8 → meta → GB18030 vs apparent（含 Big5 乱码特征回退）→ 替换解码 → latin-1；避免 requests 对未声明 `text/*` 的 ISO-8859-1 默认导致中文乱码。
- **摘要后处理不硬截断**：提示词要求 150 字内，但为保护链接完整性不硬截断模型输出；README FAQ 已说明不同模型可能略长。降级摘要按需求取正文前 200 字（因此真实降级摘要长度 246–287 字符，属设计预期）。
- **401/403/400 不重试**：避免浪费与封禁风险；429/5xx/超时/连接失败按配置指数退避；`max_retries=0` 关闭 SDK 自身重试，重试完全由业务层控制与记录。
- **Webhook 内容长度**：企业微信按 UTF-8 字节安全截断至 4096；Server酱标题 32 字符；PushPlus 标题 100 字符/正文 20000 字符；邮件主题前缀等均按渠道限制处理。
- **邮件**：纯文本 + HTML 双部分；HTML 正文先 `html.escape`；中文主题 RFC2047；收件人支持逗号/分号/换行；SSL 与 STARTTLS 分支；`refused` 收件人判失败；finally `quit`/`close`；密码只在 `secrets` 用于脱敏，不落日志。
- **调度**：`max_instances=1` 防重入；`coalesce=True` 合并漏触发；`misfire_grace_time` 取 `max(60, min(3600, interval*60))` 秒；启动即执行通过 `next_run_time=now` 实现；每个目标独立 Job，单目标异常隔离；`BlockingScheduler` 适合 Windows 常驻/任务计划程序场景。
- **UI 数据一致性**：每次 rerun 重新读取配置/DB；手动抓取后 `st.rerun()`；历史表时间本地化；孤儿目标（配置删除但 DB 有历史）保留展示；目标删除只改 YAML、不删历史；这些设计在 README 与界面文案中均有说明。

---

## 8. 发现的问题与处理

### P0（阻断交付）：无

### P1（主要功能缺陷）：无

### P2-1：`streamlit>=1.49` 未覆盖 `LinkColumn(alignment=...)`（已修复并复验）

- **发现**：`requirements.txt` 原为 `streamlit>=1.49`（注释称 1.49+ 组件参数），但 `app.py:1005` 使用 `st.column_config.LinkColumn("原文链接", width=110, display_text="打开原文", alignment="center")`；`alignment` 参数在 **Streamlit 1.56.0** 才加入。1.49–1.55 环境打开“抓取历史”（有记录时）会 `TypeError: LinkColumn() got an unexpected keyword argument 'alignment'`。
- **证据**：
  - 1.49.0 官方文档 `LinkColumn` 签名：`LinkColumn(label=None, *, width=None, help=None, disabled=None, required=None, pinned=None, default=None, max_chars=None, validate=None, display_text=None)`（无 `alignment`）；1.50.0 文档同样无；
  - 1.56.0 release notes：“st.dataframe column configuration now supports an alignment parameter (#14333, #12106)”；
  - 当前环境 1.68.0 实测正常（AppTest 历史表 + 真实浏览器 4 条历史均正常渲染）。
- **修复（lead）**：`requirements.txt:17` 改为 `streamlit>=1.56`（注释说明 `width="stretch"` 1.49+ 与 `LinkColumn alignment` 1.56+）；README 第 134、512 行同步为 1.56；保留 `alignment`（未降级兼容旧版）。
- **复验**：requirements 已含 `streamlit>=1.56`，`pip install -r requirements.txt` exit 0（已装 1.68.0 满足）；全量 231 通过；E2E AppTest 历史表与真实浏览器历史表渲染正常。**状态：已修复，无遗留。**

### P2-2：全新数据库首次并发初始化 `database is locked`（已修复并独立复验）

- **发现**：`core/storage.py` 原 `_connect` 在每条连接上执行 `PRAGMA journal_mode=WAL`。在**全新数据库**上，多线程/多进程首次同时初始化时，该 PRAGMA 的锁等待不受 `busy_timeout` 控制，会抛 `sqlite3.OperationalError: database is locked`（原 `storage.py:142`）。
- **原始复现证据**（修复前）：
  - 8 线程对全新 DB 同时 `storage.save_record(...)`：约 4/12 轮出现 `OperationalError`；`storage.init_db` 8 线程：约 3/10 轮出错；traceback 指向 `core/storage.py:142 conn.execute("PRAGMA journal_mode=WAL")`；
  - 确定性复现：连接 A 在 rollback 模式新建库并保持未提交写事务，另一连接 `storage.init_db()` → 立即（0.0s）`OperationalError: database is locked`；
  - 在调度器中该异常被 `run_once` 最外层兜住 → 目标 `failed`（“未预期异常：OperationalError: database is locked”）；`main.main` 的 DB 初始化失败会返回 1；
  - 影响范围：正常单进程启动不受影响（`main.main`/`app` 都会先 `init_db`），但 `python main.py` 与 `streamlit run app.py` 首次同时启动、或直接并发使用 `MonitorScheduler`/`storage` 且未预初始化时可能触发；与“并发同内容保存只成功一条”的验收场景直接相关。
- **修复（lead，`core/storage.py`）**：
  - 新增 `_enable_wal()`（`storage.py:132`）：先设 `busy_timeout`，查询当前 `journal_mode`（已是 `wal` 直接返回），仅在非 WAL 时尝试切换；遇 `locked/busy` 短重试 6 次（0.05s 指数退避，合计约 1.55s）后降级为默认日志模式并 warning，不再向上抛异常；
  - 新增进程内 `_INIT_LOCK`（`storage.py:65` / `init_db` `storage.py:218`）串行化同一进程内的首次初始化；
  - `_connect`（`storage.py:173`）调整顺序：`busy_timeout` → `_enable_wal` → `synchronous=NORMAL`；
  - 新增 `tests/test_storage_fresh_init.py` 3 个回归用例：8 线程 × 8 轮并发 `init_db`；8 线程 × 12 轮并发 `save_record` 同内容（唯一成功 1 条）；已存在 WAL 库反复读写。
- **本 verifier 独立复验（不依赖上述回归测试）**：
  - 8 线程全新 DB 并发 `init_db`：**0/12 轮出错**；
  - 8 线程全新 DB 并发 `save_record` 同内容：**0/12 轮出错**，每轮仅 1 条成功、7 个 `None`，最终 `journal_mode=wal`；
  - 4 个子进程 × 10 轮同时首次 `init_db` + `save_record`：**0/10 轮进程错误**，每轮恰好 1 条记录；
  - 确定性短锁（外部连接持写事务 0.3s 后提交）：`init_db` 成功、`0.37s`、最终 `wal`；
  - 确定性中锁（持锁 3s 后提交）：`_enable_wal` 约 1.55s 后降级并 warning，`init_db` 等待锁释放后于 `3.10s` 成功（`delete` 模式）；下一次 `init_db` `0.01s` 恢复 `wal`；
  - 确定性长锁（外部连接长期不释放）：`init_db` 在忙等待耗尽后于 `34.52s` 抛 `OperationalError: database is locked` —— 这是 **SQLite 对长事务的合法锁等待/超时语义**，并非原短竞争缺陷；README FAQ 已提示“避免用其他工具对数据库执行长事务或独占锁”。
  - E2E 用例 12（全新 DB 8 线程 × 6 轮）与用例 13（6 线程并发 `run_once`）通过；全量 231 通过。
- **状态：已修复**；残余说明：外部长事务（> 约 30s）仍会等锁并最终报错，属 SQLite 正常行为与已知限制；若未来需要更强容错可在调用侧增加重试/告警（非本次交付阻塞项）。

### 观察项（非阻塞，交付前建议处理）

| # | 观察项 | 建议 |
| --- | --- | --- |
| 1 | README 测试计数：验收过程中 lead 曾同步为 230 / 21；verifier 收尾新增第 22 个独立用例（AppTest 目标管理）后，实测为 **231 / 22** | **已完成**：lead 已将 README 第 447/463/562 行同步为 231 / 22（交付前复核，无遗留） |
| 2 | 验收时项目内存在真实运行产物：`data/monitor.db`（4 条）、`logs/real-run-*.txt`、`logs/monitor.log`（含 `--check` 追加行）、`__pycache__`、`.pytest_cache`、`.ruff_cache` | **已完成**：lead 已在交付前清理上述运行产物（README 已声明仓库不含运行日志/数据库）；`data/.gitkeep`、`docs/images/` 与 `docs/verification.md` 保留 |
| 3 | `python main.py --once` 在单目标失败时仍返回 0（`main.py:248-250` 注释：便于任务计划程序固定频率继续巡检） | 属有意设计且 README 已说明；若用于 CI 判失败，可后续增加 `--strict` 参数（非本次要求） |
| 4 | 项目不是 git 仓库，`.gitignore` 仅按内容核对，无法用 git 验证忽略 | 如需作为简历仓库初始化 git，建议先清理运行产物再 `git init` 并确认 `git status --ignored` |
| 5 | `docs/images/dashboard.png`、`dashboard-overview.png` 为演示数据截图（`docs/images/README.md` 已如实标注）；`dashboard-live.png` 为真实启动截图 | 保留现有诚实标注；本次验收未修改截图 |
| 6 | 真实 `--once` 的 `python.org` 耗时约 27–29s（验收时点），海外站点网络波动明显 | README FAQ 已提示可调 `HTTP_TIMEOUT`/更换目标/代理；用户环境不同耗时可能差异较大 |

---

## 9. 限制与未验证项

1. **真实第三方推送未发生**：本次验收未配置真实密钥，**没有真实发送**任何邮件、企业微信群机器人、Server酱、PushPlus 消息。已用本地 Mock HTTP 服务 + 假 `smtplib.SMTP_SSL` 等价验证：请求 URL/方法/载荷/成功码判定/失败隔离/长度截断/MIME 结构/主题编码/收件人/SSL 上下文/脱敏；真实送达与平台侧限制需用户填 `.env` 后执行 `python main.py --once` 验证。
2. **真实大模型调用未发生**：未调用任何真实 OpenAI 兼容服务。已用本地 `/v1/chat/completions` Mock 验证请求体（模型、prompt、temperature、max_tokens）、重试次数、401 不重试、500/连接失败降级、后处理补链接/标题；真实模型的中文质量、150 字服从度、输出长度需用户验证（程序不硬截断模型输出）。
3. **真实网络抓取仅覆盖验收时点**：`python.org/jobs`、`chinanews` 滚动新闻、`smzdm` 在 2026-12-16 02:28–02:29 可访问并解析成功；站点改版/反爬/地区网络差异可能导致选择器失效或超时（程序有回退与重试，但不会自动适配改版）。验收时 `python.org` 约 27–29s，属真实网络波动。
4. **最低版本矩阵未实机验证**：`streamlit>=1.56`、`openai>=1.40`、`APScheduler>=3.10`、`pandas>=2.2` 的最低版本通过官方文档/发布说明与当前最新版本（1.68.0 / 3.69.1 / 3.11.3 / 3.1.0）实测核对，未实际降级安装逐一验证；如需严格兼容性承诺，建议在干净环境按最低版本做一次矩阵测试。
5. **长事务锁**：外部进程长期持有未提交写事务时，SQLite 忙等待耗尽（实测约 34.5s）会报 `database is locked`；这是 SQLite 语义，README FAQ 已提示避免长事务。正常应用路径（`main`/`app`）不持长事务。
6. **常驻运行时长**：调度器真实线程测试验证了“启动即执行/跳过启动/关闭退出”，但未做数小时级常驻压力/内存泄漏/日志轮转实跑；日志轮转使用标准 `RotatingFileHandler`（5MB×3）。
7. **Windows 任务计划程序**：README 提到 `--once` 可配合任务计划程序，但本次未实际注册系统计划任务验证。
8. **真实浏览器交互深度**：真实浏览器验证了页面加载、指标/表格/无错误；真实浏览器中未逐个点击“开始抓取/添加/暂停/删除”（这些交互由 AppTest 驱动真实 `scheduler`/`config` 验证；既有 23 个 UI 测试亦覆盖）。AppTest 与真实浏览器在 `st.rerun`/canvas 渲染层存在差异，但页面脚本逻辑相同。
9. **STARTTLS（587 端口）真实握手**：假 SMTP 验证了 `SMTP_USE_SSL=false` + `SMTP_USE_TLS=true` 分支的调用参数（既有 `test_notifier.py` 覆盖）；未连真实 SMTP 服务器做 TLS 握手。
10. **多进程写入**：独立验证了 4 进程同时首次 `init_db`+`save_record` 的唯一性与无锁错误；未做多进程长时间高频混合读写压测。
11. **`--target` 与 `--skip-startup-run`**：既有 `tests/test_main.py` 覆盖 `--target`（含暂停目标）与非法目标；本次独立 E2E 覆盖 `--once`/`--check`/`--target` 相关行为中的暂停跳过与非法入口；未在真实网络下单独执行 `--target` 冒烟。
12. **交付数据清理**：验收时项目 DB/logs 含真实运行数据；交付前由 lead 清理（见 5.4）。本报告中的“真实网络冒烟”结果基于验收时点的临时副本与真实网络，清理后仍可通过 `python main.py --once` 复现抓取（需网络）。

---

## 10. 验收过程记录与 verifier 写入范围声明

- **写入范围**：本 verifier 仅写入 `tests/test_e2e_acceptance.py` 与 `docs/verification.md`（均在授权范围内）；**未修改**任何生产代码、`config.py`、`app.py`、`main.py`、`core/*`、`monitors.yaml`、`requirements.txt`、`README.md`、`.env.example`、`.gitignore`、其他测试文件或项目 `data/monitor.db`。真实网络 `--once` 仅在 `%TEMP%` 临时副本中执行；并发/锁探针使用 `%TEMP%` 临时目录；Streamlit 冒烟只读页面；`--check` 为任务要求的低副作用真实命令（仅追加日志行，DB 数据未变）。
- **验收时间线（2026-12-16）**：
  - 02:14–02:16 读取需求/生产代码/既有测试；运行基线 `pytest -q`（当时 206 passed / 26.5s）与 `pip install`；
  - 02:17–02:24 编写并稳定独立 E2E（发现并修正自测中“哈希空白折叠”与 Server酱/PushPlus 标题不含邮件前缀等期望值，均为 verifier 自测问题，非产品缺陷）；
  - 02:26 向 lead 报告 2 个 P2（Streamlit 最低版本、全新库首次并发初始化锁）；同时说明基线早于 lead 收尾改动，将按冻结状态重跑；
  - 02:27–02:28 lead 修复 P2-1/P2-2，并补充 `tests/test_storage_fresh_init.py`、更新 README/requirements；
  - 02:28–02:34 在冻结状态上复验：独立并发/跨进程/锁探针；真实 `--once`（临时副本，02:28:56 复制，exit 0/32.7s/3 目标）；`--check`（exit 0/1.83s）；Streamlit 真实启动（端口 58766）；E2E 22 通过；全量 231 通过（38.85s）；
  - 02:34–02:37 增加第 22 个 AppTest 目标管理用例并重跑 E2E/全量（231 passed），完成静态扫描与报告撰写；02:35:58 只读核对 DB 时产生 `-wal/-shm` 旁路文件（主库数据未变）。
- **未修改既有测试**：既有 206 个测试原样保留并通过；新增 3 个回归用例由 lead 编写；独立验收 22 个由 verifier 编写。

---

## 11. 交付前检查清单（建议 lead 执行）

- [x] 将 README 第 447 行“231 个”、第 463 行“22”、第 562 行“231 个”同步为 **231 / 22**（实测值）。（已完成）
- [x] 清理运行产物：`data/monitor.db`（及 `-wal/-shm`）、`logs/`、`__pycache__/`、`.pytest_cache/`、`.ruff_cache/`；保留 `data/.gitkeep`、`docs/images/`、`docs/verification.md`、`README.md`。（已完成）
- [x] 确认 `.env` 仍不存在（仅 `.env.example`）；交付说明提醒用户复制 `.env.example` → `.env` 并填写真实密钥。（已确认：`Test-Path .env == False`）
- [ ] 可选：初始化 git 并核对 `git status --ignored`；如做严格兼容性承诺，补最低版本矩阵实测。
- [ ] 用户侧验收：`python main.py --check` → 填 `.env` → `python main.py --once`（确认真实推送/模型）→ `streamlit run app.py`。

---

**交付状态补充（lead，验收后收尾）**：交付前已再次执行全量测试（复跑 `231 passed in 38.52s`；验收主记录为 `38.85s`），同步 README 计数为 231/22，并清理 `data/monitor.db`（含 `-wal/-shm`）、`logs/`、`__pycache__/`、`.pytest_cache/`、`.ruff_cache/`；最终交付树仅保留源码、配置模板、`monitors.yaml`、`README.md`、`tests/`、`docs/`、`data/.gitkeep`、`.env.example`、`.gitignore` 与 `requirements.txt`，且不含 `.env`。报告第 5 节中的真实运行数据是验收时点的留档证据，交付后首次运行会重新生成数据库与日志。验收后另新增项目讲解 PDF（`docs/网页监控与AI摘要推送-项目讲解.pdf`，16 页）及可重建源文件 `docs/pdf-src/`；其内容与上述验收结论一致，不改变本项目代码与测试结果。

**最终结论：可交付。** 功能需求逐项满足，231 个离线测试全绿，真实抓取/CLI/Streamlit 冒烟通过；2 个 P2 已修复并经独立复验；真实第三方推送与真实大模型需用户填入自己的密钥后验证（本地 Mock 已做等价验证），未夸大任何真实发送行为。
