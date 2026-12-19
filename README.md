# 网页监控 + AI 摘要推送

[![CI](https://github.com/shiyifei05325/web-monitor-ai/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shiyifei05325/web-monitor-ai/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-231%20passed-brightgreen)](#测试与验证)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[English](README.en.md) | 简体中文

> Python 3.13 · Windows · SQLite · APScheduler · OpenAI 兼容接口 · Streamlit

一个可直接运行的“网页监控 → 内容去重 → AI 中文摘要 → 多渠道推送”项目：按目标配置 CSS 选择器抓取招聘、新闻、消费价格等页面，内容真正变化时才调用大模型生成摘要，并通过邮件、企业微信群机器人、Server酱或 PushPlus 推送，同时提供 Streamlit 管理界面。

项目除大模型 token 费用外没有固定基础设施成本：数据库使用标准库 SQLite，邮件使用标准库 `smtplib`，推送优先使用免费渠道；即使没有大模型 Key 或没有推送渠道，也能以降级模式完成抓取、去重、入库，不会崩溃。

## 项目讲解 PDF

> **项目讲解手册（PDF，16 页）**：[docs/网页监控与AI摘要推送-项目讲解.pdf](docs/网页监控与AI摘要推送-项目讲解.pdf)
>
> 内容包括：项目背景与目标、系统架构、一次抓取的生命周期、抓取与解析、去重与存储（含并发初始化 bug 复盘）、AI 摘要、多渠道推送、调度与 Streamlit 界面、测试体系、真实验收与 P2 问题闭环、运行指南、3 分钟面试讲解与高频追问。
>
> PDF 源文件位于 `docs/pdf-src/`（HTML + CSS + 构建脚本），可重新生成：
> `python docs/pdf-src/build_pdf.py --preview <预览目录>`。
> 重建需要 Playwright、PyMuPDF、系统 Edge 以及系统字体 Microsoft YaHei / SimSun（缺失时会回退到 Noto / Source Han）；这些仅用于生成文档，不属于运行时依赖。

## 界面预览

![真实运行界面](docs/images/dashboard-live.png)

上图是**真实运行** `streamlit run app.py` 的首屏（采集于验收时）：读取项目真实 `monitors.yaml` 与 `data/monitor.db`；当时尚未填写 `.env`，因此处于“降级摘要、仅入库不推送”的状态。交付目录已清理运行数据库与日志，首次运行会自动重新创建。

完整页面（含抓取历史、目标管理、页脚）可查看 [dashboard.png](docs/images/dashboard.png)。该图与 `dashboard-overview.png` 使用**演示数据**渲染，记录标题均带 `【演示数据】` 前缀，用于展示完整交互与推送状态；生成方式与边界见 [docs/images/README.md](docs/images/README.md)。

## 功能特性

- **多目标监控**：`monitors.yaml` 支持任意多个目标，每个目标可独立配置 URL、标题/正文 CSS 选择器、抓取间隔、启用状态、推送渠道和自定义请求头。
- **真实内容哈希去重**：对规范化后的标题与正文计算 SHA-256，以 `(url, content_hash)` 为唯一键存入 SQLite；已处理过的重复内容不会再次调用模型或推送。数据库唯一约束 + 进程内检查双重保障，多线程/多进程并发也不会重复入库；并发首轮可能各自调用一次模型，但只保证 1 条入库、1 次推送。
- **AI 中文摘要**：兼容 DeepSeek、智谱、硅基流动等 OpenAI 兼容接口；提示词要求输出标题、2–3 条核心要点和原文链接。瞬时错误指数退避重试，401 等不可重试错误立即停止；最终失败时降级为正文前 200 字，绝不阻断流程。
- **四渠道推送**：邮件（SMTP + SSL/TLS）、企业微信群机器人、Server酱 Turbo、PushPlus；每个渠道独立 try/except，一个失败不影响其他渠道；日志和返回结果对密钥、Webhook、SendKey、Token 做脱敏，并遵守各渠道的长度限制。
- **常驻调度**：APScheduler `BlockingScheduler`，每个启用目标注册独立 `IntervalTrigger`，支持启动立即执行一轮、`--skip-startup-run`、`--once` 单轮巡检和 `--target` 指定目标。`max_instances=1`、`coalesce=True`、误触发宽限与异常隔离避免任务堆积。
- **Streamlit 管理界面**：查看配置状态、目标列表、抓取历史；手动触发单个/全部启用目标；在线添加、暂停/启用、删除目标；使用 pandas 表格展示并支持历史筛选。
- **可观测性**：抓取、解析、去重、摘要、入库、推送各阶段均有结构化日志；同时输出控制台与按大小轮转的 UTF-8 日志文件。
- **健壮配置**：`.env` + YAML；启动时校验并提示缺失项；目标配置逐条校验，坏目标跳过、不影响其他目标；YAML 写入采用临时文件 + `os.replace` 原子替换。
- **自动化验证**：覆盖抓取重试、编码、解析回退、SQLite 并发去重、模型重试/降级、四渠道推送、推送隔离、调度注册、CLI 与 Streamlit 页面；全部离线、确定性测试，另有真实网络与真实启动冒烟记录。

## 项目架构

```mermaid
flowchart LR
    Y[monitors.yaml] --> S[MonitorScheduler / --once / 手动抓取]
    S --> F[fetcher<br/>重试 / 退避 / 编码识别]
    F --> P[parser<br/>CSS 选择器 / 正文清洗 / 回退]
    P --> H[compute_content_hash<br/>SHA-256]
    H --> D{SQLite 去重<br/>url + content_hash}
    D -- 已存在 --> X[跳过：不摘要、不入库、不推送]
    D -- 新内容 --> L[summarizer<br/>OpenAI 兼容接口]
    L -- 失败或未配置 --> B[降级摘要<br/>正文前 200 字]
    L --> DB[(records 表)]
    B --> DB
    DB --> N[notifier<br/>逐渠道路由]
    N --> E[SMTP 邮件]
    N --> W[企业微信群机器人]
    N --> SC[Server酱]
    N --> PP[PushPlus]
    B --> N
    DB --> UI[Streamlit 管理界面]
```

关键点：

1. **先解析、再算哈希、再去重**，重复内容不会进入模型与推送环节；
2. **摘要失败不阻断**，降级摘要仍会入库并推送；
3. **入库先于推送**，推送失败不会丢失内容记录；
4. **单目标异常隔离**：抓取失败、解析为空、模型失败、某渠道失败都只影响当前目标/渠道，不中断调度进程；
5. **配置与运行分离**：`.env` 管密钥与运行参数，`monitors.yaml` 管目标，`data/monitor.db` 存历史，`logs/monitor.log` 存日志。

## 目录结构

```text
web-monitor-ai/
├── main.py                    # 程序入口：--once / --check / 常驻调度 / --target
├── app.py                     # Streamlit 管理界面
├── config.py                  # Settings、MonitorTarget、.env / YAML 读写、日志初始化
├── monitors.yaml              # 监控目标配置（默认 3 个公开示例）
├── requirements.txt           # 依赖（不锁死具体小版本）
├── .env.example               # 环境变量模板（含中文注释与示例值）
├── .gitignore                 # 忽略 .env、数据库、日志、缓存、虚拟环境
├── .gitattributes             # 统一行尾，声明二进制文件
├── .editorconfig              # 统一编码与缩进
├── README.md                  # 中文完整文档
├── README.en.md               # 英文简介
├── CHANGELOG.md               # 版本更新日志
├── LICENSE                    # MIT 开源许可证
├── .github/
│   ├── workflows/ci.yml       # GitHub Actions CI：Windows + Python 3.13 运行全部测试
│   ├── ISSUE_TEMPLATE/        # Bug 反馈 / 功能建议模板
│   └── PULL_REQUEST_TEMPLATE.md
├── core/                      # 7 个模块
│   ├── __init__.py
│   ├── fetcher.py             # 网页抓取：重试、退避、超时、编码、大小上限
│   ├── parser.py              # BeautifulSoup(lxml) 标题/正文提取与回退
│   ├── storage.py             # SQLite 存储、SHA-256、唯一约束、统计查询
│   ├── summarizer.py          # OpenAI 兼容调用、重试、后处理、降级摘要
│   ├── notifier.py            # 邮件 / 企业微信 / Server酱 / PushPlus
│   └── scheduler.py           # 流水线编排、RunResult、APScheduler 封装
├── tests/                     # 单元测试、集成测试、独立验收测试、本地 Mock 服务
│   ├── __init__.py
│   ├── mock_services.py
│   ├── test_config.py
│   ├── test_fetcher.py
│   ├── test_parser.py
│   ├── test_storage.py
│   ├── test_storage_fresh_init.py
│   ├── test_summarizer.py
│   ├── test_notifier.py
│   ├── test_scheduler.py
│   ├── test_main.py
│   ├── test_app.py
│   └── test_e2e_acceptance.py
├── docs/
│   ├── images/                # 界面截图与截图说明
│   ├── pdf-src/               # 项目讲解 PDF 的 HTML / CSS / 构建脚本
│   ├── verification.md        # 独立验收报告（命令、结果、逐项对照）
│   └── 网页监控与AI摘要推送-项目讲解.pdf   # 16 页项目讲解与面试答辩手册
├── logs/                      # 运行自动创建；被 .gitignore 忽略
└── data/
    └── .gitkeep               # 运行后生成 monitor.db（被 .gitignore 忽略）
```

> 说明：本仓库不包含 `.env`、真实密钥、运行日志或数据库文件。克隆后首次运行会自动创建 `data/monitor.db` 与 `logs/monitor.log`。

## 快速开始

### 1. 环境与依赖

- Windows 10/11；
- Python 3.13（已在 3.13.15 上完整验证，使用全局环境，不创建虚拟环境）；
- 可访问目标网页与所选大模型 / 推送服务的网络。

在项目根目录执行：

```powershell
python -m pip install -r requirements.txt
```

国内网络如遇下载慢，可临时指定镜像：

```powershell
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> `streamlit>=1.56` 是页面使用 `width="stretch"`（1.49+）与 `LinkColumn` 的 `alignment`（1.56+）等组件参数的最低要求；`APScheduler` 限定 3.x，因为项目使用 `BlockingScheduler`。

### 2. 填写 `.env`

```powershell
Copy-Item .env.example .env
```

然后编辑 `.env`，至少填写大模型三项与至少一个推送渠道。**`.env` 已被 `.gitignore` 忽略，不要提交真实密钥。**

大模型示例（OpenAI 兼容接口）：

| 厂商 | `LLM_BASE_URL` | `LLM_MODEL` 示例 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` |

推送渠道任选其一即可开始（详见下文“推送渠道申请与配置”）：

```dotenv
WECHAT_WORK_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key
```

如果暂时没有 Key，也可以直接跳到下一步：程序会打印配置缺失提示，使用正文摘录作为降级摘要，并且只入库、不推送。

> **只保留要启用的渠道。** `.env.example` 中各渠道都有示例占位值，复制后请把不用的渠道变量清空或删除对应行；程序按“值非空”判断渠道是否已配置，保留占位值会被当作已配置并尝试向示例地址投递。大模型三项若暂时不用，也建议清空，避免对示例地址发起请求后重试。

### 3. 检查目标配置

项目自带 3 个公开示例目标，打开 `monitors.yaml` 可按需修改：

| 目标 | 类别 | 地址 | 抓取间隔 |
| --- | --- | --- | --- |
| Python 官方招聘 | 招聘信息 | `https://www.python.org/jobs/` | 360 分钟 |
| 中国新闻网滚动新闻 | 新闻 | `https://www.chinanews.com.cn/scroll-news/news1.html` | 15 分钟 |
| 什么值得买消费精选 | 商品/消费价格 | `https://www.smzdm.com/` | 60 分钟 |

先做一次不抓取的自检：

```powershell
python main.py --check
```

### 4. 运行

```powershell
# 立即执行一轮所有启用目标后退出（适合验证、也适合配合 Windows 任务计划程序）
python main.py --once

# 常驻调度：默认启动后立即执行一轮，之后按各目标间隔运行；Ctrl+C 退出
python main.py

# 只处理指定目标（手动触发暂停目标也可用）
python main.py --once --target "Python 官方招聘"

# 常驻模式启动时不立即抓取，等第一个间隔到期再运行
python main.py --skip-startup-run
```

管理界面（另开一个终端，建议与常驻进程同时运行）：

```powershell
streamlit run app.py
```

默认浏览器打开 `http://localhost:8501`。也可以指定端口：

```powershell
streamlit run app.py --server.port 8502
```

> 修改 `monitors.yaml` 后，正在运行的常驻 `python main.py` 需要重启才会应用变更；Streamlit 页面每次交互会重新读取 YAML 与数据库。建议在页面中添加/暂停目标后重启常驻进程；页面上的“立即抓取”不依赖常驻进程，可随时独立使用。

## 配置详解

### `.env` 主要配置

完整模板见 [.env.example](.env.example)，每项都有中文注释。核心项：

| 分组 | 变量 | 说明 |
| --- | --- | --- |
| 大模型 | `LLM_BASE_URL` | OpenAI 兼容接口地址（通常以 `/v1` 结尾） |
| 大模型 | `LLM_API_KEY` | API Key |
| 大模型 | `LLM_MODEL` | 模型名称 |
| 大模型 | `LLM_TIMEOUT` | 单次请求超时秒数，默认 `60` |
| 大模型 | `LLM_MAX_RETRIES` | 失败后的重试次数（不含首次），默认 `2`；指数退避 |
| 大模型 | `LLM_MAX_CONTENT_CHARS` | 送入模型的正文最大字符数，默认 `6000` |
| 大模型 | `LLM_RETRY_BASE_SECONDS` | 重试退避基数，默认 `1` |
| 邮件 | `SMTP_HOST` / `SMTP_PORT` | SMTP 服务器与端口（QQ/163 常用 `smtp.qq.com`/`smtp.163.com`，端口 `465`） |
| 邮件 | `SMTP_USER` / `SMTP_PASSWORD` | 发件邮箱与**授权码**（不是登录密码） |
| 邮件 | `EMAIL_TO` | 收件人，多个地址用英文逗号分隔 |
| 邮件 | `SMTP_USE_SSL` / `SMTP_USE_TLS` | `465` 用 SSL（默认 true）；`587` 可设 `SMTP_USE_SSL=false`、`SMTP_USE_TLS=true` |
| 企业微信 | `WECHAT_WORK_WEBHOOK` | 群机器人 Webhook 完整地址 |
| Server酱 | `SERVERCHAN_KEY` | Server酱 Turbo 的 SendKey |
| PushPlus | `PUSHPLUS_TOKEN` | PushPlus Token |
| PushPlus | `PUSHPLUS_TOPIC` | 可选，群组编码 |
| 抓取 | `HTTP_TIMEOUT` | 单次网页请求超时秒数，默认 `20` |
| 抓取 | `HTTP_MAX_RETRIES` | 失败后的重试次数，默认 `3`（即最多 4 次尝试，满足“至少 3 次重试”） |
| 抓取 | `HTTP_BACKOFF_SECONDS` / `HTTP_BACKOFF_MAX_SECONDS` | 指数退避基数与上限 |
| 抓取 | `HTTP_MAX_BYTES` | 单页响应体上限，默认 5 MB，超过即中止下载 |
| 运行 | `LOG_LEVEL` / `LOG_FILE` | 日志级别与路径；`LOG_FILE` 留空使用 `logs/monitor.log` |
| 运行 | `TIMEZONE` | 调度时区；留空使用系统本地时区，如 `Asia/Shanghai` |
| 运行 | `RUN_ON_STARTUP` | 常驻启动时是否立即执行一轮，默认 `true` |

高级/测试用可选变量（`SERVERCHAN_API_BASE`、`PUSHPLUS_API_URL`、`PUSHPLUS_TEMPLATE`、`PUSHPLUS_TOPIC`、`EMAIL_SUBJECT_PREFIX`、`SMTP_FROM`、`SMTP_TIMEOUT`、`SMTP_USE_SSL`、`SMTP_USE_TLS`、`USER_AGENT` 等）均在 `.env.example` 中说明。`SERVERCHAN_API_BASE` 与 `PUSHPLUS_API_URL` 默认指向官方地址，只有自建代理或本地 Mock 测试时才需要修改。

### `monitors.yaml` 教程

```yaml
targets:
  - name: Python 官方招聘            # 唯一名称，用于日志、历史、推送
    url: https://www.python.org/jobs/
    title_selector: h1               # 可留空 → <title>
    content_selector: .list-recent-jobs  # 可留空 → <body> 文本
    interval_minutes: 360            # 正数，支持小数（测试/调试可设 0.5）
    enabled: true                    # false = 暂停，不参与常驻调度
    notify:                          # 推送渠道
      - email
      - wechat_work
      - serverchan
      - pushplus
    # headers:                       # 可选：自定义请求头
    #   Referer: https://example.com/
    #   Accept-Language: zh-CN,zh;q=0.9
```

字段说明：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 唯一名称。重名时后出现的会跳过并告警；追加/保存时重复会直接报错 |
| `url` | 是 | 仅支持 `http://` / `https://`，不能包含空白 |
| `title_selector` | 否 | CSS 选择器；支持逗号多选。匹配多个元素时用中文分号连接去重；空/失效时回退 `<title>` |
| `content_selector` | 否 | CSS 选择器；支持多个匹配区域按文档顺序合并；空/失效/无有效文本时回退 `body`（清理导航、页眉、页脚、表单等噪声） |
| `interval_minutes` | 否 | 抓取间隔分钟，默认 `30`；正数，支持小数 |
| `enabled` | 否 | 是否参与常驻调度，默认 `true`；暂停目标仍可在 CLI/UI 中手动触发一次 |
| `notify` | 否 | 渠道列表；**省略**表示跟随 `.env` 中所有已配置渠道；**空列表 `[]`** 表示只入库不推送；显式列表只推送到这些渠道（未配置渠道会被跳过并记录） |
| `headers` | 否 | 可选请求头映射，会覆盖默认 UA / Accept / Accept-Language 中的同名项，其他默认头保留 |

选择器使用建议：

- 用浏览器的开发者工具（F12 → Elements）确认标题、正文容器的 class/id；优先选择稳定、语义化的 class，避免带随机 hash 的 class。
- 对列表页，`content_selector` 指向列表容器即可（如 `.list-recent-jobs`、`.content_list`、`.feed-list`）；页面变化时整块哈希自然变化。
- 页面结构改版时，日志会提示 `标题选择器...未提取到有效文本` 或 `正文选择器...回退`；重新确认选择器，或留空回退整页正文。
- 需要登录、强反爬或完全依赖 JavaScript 动态渲染的页面不在本项目的设计范围内（参见“已知限制”）。

> 通过 Streamlit 页面添加、暂停、删除目标会重写 `monitors.yaml`，原有注释和手工排版会被统一的文件头注释覆盖。复杂配置建议直接编辑 YAML，并重启常驻进程。

## 推送渠道申请与配置

四个渠道互相独立，可按目标选择；全部为免费或零成本方案。配置好后先执行 `python main.py --once` 验证。

### 企业微信群机器人（重点）

1. 安装并登录**企业微信**（个人可免费注册一个企业；机器人消息只能发到所在群）。
2. 创建一个群聊（可以拉一位同事/自己的另一个账号进群；将群命名为“网页监控”之类）。
3. 在群聊右上角点击 `...` → **群机器人** → **添加机器人** → **新创建一个机器人**，填写名称（如“网页监控助手”）。
4. 创建完成后复制 **Webhook 地址**，形如：
   `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxxxx-xxxx-xxxx`
5. 写入 `.env`：
   ```dotenv
   WECHAT_WORK_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key
   ```
6. 在目标 `notify` 中保留 `wechat_work`，执行 `python main.py --once`。群机器人使用 `markdown` 消息类型，正文会包含目标、标题、摘要与原文链接；内容超过 4096 字节时会按 UTF-8 字符安全截断。

注意事项：

- Webhook 中的 `key` 等同于发送凭证，不要发到公开仓库或群聊；`.env` 已被忽略，日志也会脱敏。
- 企业微信群机器人有频率限制（通常每分钟 20 条），监控目标较多或间隔很短时请合理设置间隔。
- 若返回 `errcode != 0`，日志会记录失败原因（如机器人被移除、Webhook 失效），其他渠道和入库不受影响。

### Server酱 Turbo

1. 访问 [sct.ftqq.com](https://sct.ftqq.com)，用微信扫码登录。
2. 按页面指引绑定微信，复制 **SendKey**（形如 `SCT...`）。
3. 写入 `.env`：`SERVERCHAN_KEY=你的SendKey`，目标 `notify` 保留 `serverchan`。
4. 程序会 POST 到 `https://sctapi.ftqq.com/{SendKey}.send`，标题最长 32 字符，正文支持 Markdown。免费版每日条数见官网说明。

### PushPlus

1. 访问 [www.pushplus.plus](https://www.pushplus.plus)，微信扫码登录。
2. 复制 **Token**；如需推到群组，再复制群组编码（`topic`）。
3. 写入 `.env`：
   ```dotenv
   PUSHPLUS_TOKEN=你的Token
   PUSHPLUS_TOPIC=可选群组编码
   ```
4. 目标 `notify` 保留 `pushplus`。接口地址默认 `https://www.pushplus.plus/send`，HTTP 200 且返回 `code=200` 视为成功。

### 邮件（SMTP）

以 QQ 邮箱为例：

1. 网页登录 QQ 邮箱 → 设置 → 账户 → 开启 **POP3/SMTP 服务**（或 IMAP/SMTP），按提示获取**授权码**。
2. 在 `.env` 中填写：
   ```dotenv
   SMTP_HOST=smtp.qq.com
   SMTP_PORT=465
   SMTP_USER=your_email@qq.com
   SMTP_PASSWORD=你的SMTP授权码
   EMAIL_TO=recipient@example.com,another@example.com
   SMTP_USE_SSL=true
   ```
3. 163 邮箱同理：`smtp.163.com` / `465` / 授权码。使用 587 端口时，请把 `SMTP_USE_SSL=false` 并设置 `SMTP_USE_TLS=true`（程序会调用 `starttls`）。
4. 目标 `notify` 保留 `email`。邮件同时发送纯文本和 HTML 两个部分，中文主题使用 RFC 2047 编码，发件人默认使用 `SMTP_USER`（也可用 `SMTP_FROM` 单独指定）。

### 推送渠道选择语义

- 目标 `notify` 省略 → 使用 `.env` 中当前已配置的所有渠道；
- 目标 `notify: []` → 只入库、不推送；
- 目标显式列出某渠道但该渠道未配置 → 该渠道记为 `skipped`，不影响其他渠道；
- 某渠道发送失败 → 记为 `failed`，其他渠道继续；记录已入库，不会因为推送失败而丢失。

## 核心设计与实现

### 1. 抓取流水线

`core/scheduler.py` 中的 `run_once(target)` 串联：

```text
抓取 → 解析 → 哈希去重 → AI 摘要 → 入库 → 推送
```

返回结构化的 `RunResult`，状态包括：

| 状态 | 含义 | 是否正常 |
| --- | --- | --- |
| `updated` | 新内容已入库；可能已推送、跳过推送或部分渠道失败 | 是 |
| `duplicate` | `(url, content_hash)` 已存在，未摘要、未入库、未推送 | 是 |
| `skipped` | 未提取到有效正文，跳过后续步骤 | 是 |
| `failed` | 抓取/解析/去重/入库等环节失败；错误已记录 | 否（但不抛出） |

状态与 `notify` 明细让 CLI、UI、日志对同一次运行有一致解释。`run_once` 永不向调用方抛异常；定时任务和 Streamlit 也各自再兜底一层。

### 2. 抓取：`core/fetcher.py`

- `requests.get(..., stream=True)`，默认真实浏览器 UA，并补充 `Accept`、`Accept-Language`；支持目标级自定义 `headers`，大小写不敏感覆盖；
- 仅 HTTP 200 视为成功；`429` 与 `5xx` 重试，其余 `4xx`/`3xx` 不重试；超时、连接错误重试；重试耗尽抛出具体异常：
  - `FetchTimeoutError`、`FetchConnectionError`、`FetchHTTPError`（含 `url`、`status_code`）、基类 `FetchError`；
- 指数退避 `base * 2^(attempt-1)`，封顶 `HTTP_BACKOFF_MAX_SECONDS`；429/503 的 `Retry-After`（秒数或 HTTP-date）优先，同时受配置上限与 30 秒绝对上限保护；
- 流式读取 + `Content-Length` 预检查，超过 `HTTP_MAX_BYTES` 立即中止下载，抛 `FetchError`（重试无意义，不重试）；
- 中文编码识别：显式非 latin-1 header → UTF-8/BOM → `<meta charset>` → GB18030 / apparent_encoding → 替换解码兜底；避免 requests 对无 charset 页面默认 latin-1 导致的中文乱码；
- 日志只记录 URL、尝试次数、原因，不记录请求头；所有 `requests` 异常都被转换为 `Fetch*` 异常。

### 3. 解析：`core/parser.py`

- `BeautifulSoup(html, "lxml")`；
- 全局移除 `script`、`style`、`noscript`、`template`、`iframe`、`svg`、`canvas` 与注释；
- 标题：选择器匹配多个元素时用 `；` 去重连接；为空、非法或匹配不到有效文本时回退 `<title>`；
- 正文：选择器匹配多个区域时按文档顺序用空行连接；为空、非法或匹配不到有效文本时先清理 `nav/header/footer/aside/form/menu`，再提取 `<body>`；无 `<body>` 时提取整页；
- 块级元素之间保留换行、行内元素直接拼接，压缩多余空白与空行；只返回 `title`、`content`、`url` 三个键；
- 任何页面结构异常、非法 CSS、空响应都不抛异常，最坏返回空标题/空正文，由流水线跳过并记录。

### 4. 去重与存储：`core/storage.py`

- `records` 表字段：`id`、`target_name`、`url`、`content_hash`、`title`、`summary`、`created_at`；
- 唯一约束 `UNIQUE(url, content_hash)`；`save_record` 捕获 `IntegrityError` 返回 `None`，因此并发/重复运行时只有一条能落库；
- `compute_content_hash(title, content)`：分别压缩标题、正文空白后用 `\n` 连接，计算 SHA-256；URL 不参与哈希，去重键为 `(url, content_hash)`，同一 URL 内容变化才算更新，不同 URL 互不影响；
- 每个公开函数入口幂等执行 `init_db`，脱离调度器也可独立使用；连接由 `contextmanager` 管理，确保 commit/rollback/close；
- 启用 WAL、`busy_timeout=30000`、`timeout=30`，支持常驻调度、CLI 与 Streamlit 并发访问；针对全新数据库并发首次初始化时 `PRAGMA journal_mode=WAL` 可能瞬时 `database is locked` 的问题，增加进程内初始化锁 + WAL 切换重试与降级（仅 WAL 切换本身失败时以默认日志模式继续；若数据库被其他写事务长期占用，则仍遵循 SQLite 语义等待至 `busy_timeout` 后报错），并通过多轮多线程/多进程并发测试验证；
- `created_at` 使用带本地时区偏移的 ISO 8601（如 `2026-12-16T02:11:25+08:00`）；`list_records` 按 `id DESC`，支持按目标过滤与条数限制；`list_targets` 分目标统计记录数与最近抓取时间；`count_records` 供页面总数指标使用。

### 5. 摘要：`core/summarizer.py`

- 通过 `openai.OpenAI(api_key, base_url, timeout, max_retries=0)` 调用 `chat.completions.create`；`base_url`、`api_key`、`model` 全部来自 `.env`；
- 提示词与项目要求的原始文本逐字一致（`SUMMARY_PROMPT_TEMPLATE`），并仅替换 `{title}`、`{content}`、`{url}`；正文超过 `LLM_MAX_CONTENT_CHARS` 时保留首部截断并在正文末尾附“内容过长，已截断”提示；
- 首次调用 + 最多 `LLM_MAX_RETRIES` 次重试，指数退避；只重试超时、连接失败、限流、服务端 5xx、429；401/403/400 立即停止；空响应也按失败处理；
- 成功后处理：strip；缺少链接则补 `原文链接：{url}`；缺少标题则补 `标题：{title}`；不硬截断模型输出，避免破坏链接；
- 未配置、不可重试错误、重试耗尽或未预期异常统一返回 `build_fallback_summary`：`标题：...`、`摘要（自动降级）：正文规范化空白后的前 200 字`、`原文链接：...`；
- 客户端在 `finally` 中关闭；日志不打印密钥、不打印正文全文；`summarize` 永不抛异常。

### 6. 推送：`core/notifier.py`

- `format_notification(target_name, title, summary, url)` 生成统一正文：目标、标题、摘要；摘要已含链接时不重复追加；
- `send(message, channels=None, subject=None)` 返回 `{channel: ChannelResult(channel, status, detail)}`；`status` 为 `sent` / `skipped` / `failed`，`ok` 仅 `sent` 为真；
- 渠道顺序执行并去重；未知渠道 `failed`；未配置渠道 `skipped` 并说明缺什么；每渠道独立 try/except，绝不向上抛出；
- 邮件：`MIMEMultipart("alternative")` + UTF-8 纯文本/HTML；中文主题 `Header` 编码；`SMTP_SSL` 或 `SMTP` + 可选 `starttls`；`login` + `sendmail`；`finally` 中 `quit/close`；
- 企业微信：`msgtype=markdown`，按 UTF-8 字节安全截断至 4096 字节以内；HTTP 200 且 `errcode==0` 才成功；
- Server酱：`{SERVERCHAN_API_BASE}/{key}.send`，`title` ≤ 32 字符、`desp` 截断；`code==0` 才成功；
- PushPlus：`token/title/content/template`，可选 `topic`；HTTP 200 且 `code==200` 才成功；
- 所有 HTTP 请求使用 `HTTP_TIMEOUT`；失败 detail 截断并做密钥脱敏（密码、webhook、SendKey、Token 及 URL 编码变体）；日志不泄露完整 Webhook/Token。

### 7. 调度：`core/scheduler.py`

- `MonitorScheduler` 懒加载 `BlockingScheduler`；按目标 `interval_minutes` 注册 `IntervalTrigger`，job id 为 `monitor:{name}`；
- `max_instances=1`（同一目标不会重叠运行）、`coalesce=True`、`misfire_grace_time` 取间隔与 60–3600 秒边界；`replace_existing=True`；
- 默认启动后立即执行第一轮（`next_run_time=now`），之后按间隔运行；`RUN_ON_STARTUP=false` 或 `--skip-startup-run` 则等待第一个间隔；
- 禁用目标不注册任务；没有启用目标时 `start()` 抛出清晰 `ConfigError`，由 `main` 友好提示；
- 每次执行由 `_run_scheduled` 兜底，结果状态写日志；单目标失败不影响其他任务；
- `run_all_once(targets)` 顺序执行，便于 CLI 输出顺序稳定；显式 `--target` 时允许执行暂停目标，方便调试。

### 8. 管理界面：`app.py`

- 侧边栏：大模型与各渠道配置状态、数据库/日志/配置文件路径、`.env` 存在性、`settings.check()` 缺失清单、常驻进程重启提示、刷新按钮；
- 顶部指标：目标数、启用数、历史记录数、已配置渠道数；
- “立即抓取”：选择全部启用目标或单个目标（暂停目标也可手动触发），执行后把结果存 `session_state` 并 `st.rerun()`，历史/指标立即刷新；结果卡片展示状态、标题、错误/说明、各渠道结果、耗时、记录 ID；
- “监控目标”表：名称、URL（可点击）、间隔、启用状态、推送渠道、最近抓取时间、记录数；合并 YAML 与 SQLite 统计，并兼容历史中残留的“孤儿目标”；
- “抓取历史”：pandas + `st.dataframe`，支持按目标筛选、条数选择（20/50/100/200/500）、时间本地化、摘要宽列与原文链接；
- “目标管理”：添加（校验 + 默认通知渠道 + 错误提示）、暂停/启用、删除（勾选二次确认，保留数据库历史）；操作后原子写入 YAML 并 `st.rerun()`；
- 安全：抓取内容只通过 `st.text` / `st.dataframe` 纯文本展示，`unsafe_allow_html` 仅用于文件内静态 CSS；不渲染抓取到的 HTML；
- 页面不使用缓存，每次交互重新读取配置与数据库；修改 YAML 后常驻 `main.py` 仍需重启。

### 9. 日志与异常

- `config.setup_logging()` 同时输出到控制台与 `logs/monitor.log`（5 MB × 3 个备份，UTF-8）；重复调用安全；
- 每个阶段都有日志：开始抓取、抓取成功（字符数）、解析结果、去重命中、摘要长度、入库 id、各渠道结果、失败原因；异常带目标、URL、渠道等上下文；
- 预期内的抓取失败（如 404）输出简洁错误，不刷整段堆栈；未预期异常由 `run_once` 最外层记录堆栈并返回 `failed`；
- 日志脱敏：配置摘要只显示 Key 是否已配置；notifier 的 detail 与日志对密码、Webhook、SendKey、Token 脱敏；`EMAIL_TO` 等敏感信息不会打印完整值；
- Windows 控制台可能是 GBK，日志初始化会把编码错误改为替换，避免网页标题中的特殊字符导致日志模块抛异常；日志文件始终为 UTF-8。

## 测试与验证

测试全部离线、确定性、使用本地 Mock HTTP 服务与临时 SQLite，不访问真实外网、不写入项目数据库。当前共 **231 个**测试（以 `python -m pytest -q` 实测为准）。完整验收记录见 [docs/verification.md](docs/verification.md)。

### 测试分层

| 测试文件 | 用例数 | 覆盖重点 |
| --- | ---: | --- |
| `tests/test_config.py` | 28 | `.env` 解析、默认值/非法值、`check()`、目标校验、YAML 读写/原子写、重名/坏目标 |
| `tests/test_fetcher.py` | 40 | 成功/编码、自定义头、5xx/429 重试、404 不重试、超时/连接异常、退避、Retry-After、大小上限 |
| `tests/test_parser.py` | 18 | 多选择器、无选择器回退、非法/失效选择器、脚本样式清理、空白归一化、异常输入 |
| `tests/test_storage.py` | 11 | 哈希、去重、重复保存、并发写入唯一、列表/过滤/统计、上下文关闭、WAL |
| `tests/test_storage_fresh_init.py` | 3 | 全新数据库并发 `init_db`/`save_record` 不出现 `database is locked`、WAL 模式持久化 |
| `tests/test_summarizer.py` | 25 | Prompt 内容、成功调用、500 重试、401 不重试、空响应、超时/连接失败降级、截断、后处理、客户端关闭 |
| `tests/test_notifier.py` | 35 | 四渠道载荷、成功/业务错误码/HTTP 失败、未配置跳过、未知渠道、渠道隔离、长度截断、邮件 MIME/SSL/TLS、脱敏 |
| `tests/test_scheduler.py` | 18 | 全链路、去重、LLM 降级、失效/不可达 URL、空正文、notify 语义、渠道失败隔离、选择器回退、调度注册、启动即执行行为 |
| `tests/test_main.py` | 8 | `--once` 端到端、重复运行去重、失效 URL 容错、LLM 故障降级、`--check`、非法 YAML、无启用目标、`--target` |
| `tests/test_app.py` | 23 | 纯函数、空态、配置状态、表格数据、添加/暂停/删除、二次确认、手动抓取结果与刷新、错误隔离、YAML 错误 |
| `tests/test_e2e_acceptance.py` | 22 | 独立验收：全链路、四渠道、失败隔离、并发、CLI、调度器真实启动、Streamlit 页面与目标管理 |

运行全部测试（若本机开启系统代理，请先设置 `$env:NO_PROXY='*'`，避免本地 Mock 请求被系统代理拦截并返回 502）：

```powershell
$env:PYTHONIOENCODING='utf-8'
python -m pytest -q
```

仅运行独立验收测试：

```powershell
python -m pytest tests/test_e2e_acceptance.py -q
```

### 持续集成（CI）

仓库通过 GitHub Actions 在每次 push / Pull Request 到 `main` 时自动执行：`windows-latest` runner + Python 3.13，安装 `requirements.txt` 依赖后运行 `python -m pytest -q`，覆盖全部 231 个离线测试（不访问真实外网、不需要任何密钥）。工作流定义见 [.github/workflows/ci.yml](.github/workflows/ci.yml)，运行记录见仓库的 [Actions](https://github.com/shiyifei05325/web-monitor-ai/actions) 页面。

### 已完成的真实环境验证

以下为验收时在本机（Windows / Python 3.13.15 / 全局环境）实际执行的结果，不含真实第三方密钥：

1. **依赖安装**：`python -m pip install -r requirements.txt` 可正常完成；核心依赖已满足（Streamlit 1.68.0、pandas 3.1.0、openai 3.69.1、APScheduler 3.11.3 等）。
2. **真实网页抓取**：`python main.py --once` 成功访问 `python.org/jobs`、`chinanews.com.cn`、`smzdm.com`；未配置大模型时全部自动降级为正文摘录并入库，未配置渠道时推送全部记为 `skipped`；首轮得到 3 条记录。第二轮中 Python 招聘与中新网命中哈希去重并跳过摘要/推送，什么值得买因页面内容真实变化新增 1 条记录。抓取 `python.org` 时遇到两次读超时，重试后成功，验证了重试链路；这也说明真实网络存在波动，超时/重试配置可按环境调整。
3. **失效 URL 容错**：自动化测试（`test_main.py` 与 `test_e2e_acceptance.py`）覆盖 404 与连接失败：CLI 正常结束、结果标记 `failed`、日志记录原因、无 Traceback、不调用模型、不推送、不产生记录。
4. **大模型故障降级**：本地 Mock 返回 500/503/连接失败时，按配置重试后使用正文前 200 字降级摘要，仍完成入库与推送；401 不重试。
5. **四渠道推送**：本地 Mock 服务 + 假 SMTP 验证了四渠道载荷、成功与失败路径；企业微信、Server酱、PushPlus 均按各自成功码判定，邮件验证了 MIME、主题编码、登录、SSL/TLS 与收件人。**真实企业微信/Server酱/PushPlus/邮箱发送需要填入你自己的密钥/授权码后才能验证；本项目未内置任何真实凭证。**
6. **Streamlit 启动**：`streamlit run app.py` 在 8611 端口真实启动，HTTP 200，页面标题与目标/历史正常渲染，浏览器控制台无错误、服务端无 Traceback；截图见 `docs/images/`。
7. **独立验收**：由独立 verifier 完成代码审查与额外端到端测试，结果与逐项清单见 [docs/verification.md](docs/verification.md)。

### 对照原始需求的验证清单

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 目录结构与 `core/` 7 个文件齐全 | 通过 | 另有 `tests/`、`docs/` 增强质量 |
| 代码完整、无 TODO/占位/省略实现 | 通过 | 验收报告含静态检查结果 |
| `.env` 已填好大模型与至少一个渠道 | **需用户填写** | 仓库不包含真实密钥；`.env.example` 模板与各渠道申请步骤已提供；本地 Mock 已等价验证 |
| `monitors.yaml` 至少 3 个可访问目标 | 通过 | Python 招聘、中国新闻网、什么值得买；已在真实网络访问验证 |
| `pip install -r requirements.txt` 无报错 | 通过 | 见验收报告 |
| `python main.py --once` 完成抓取并收到推送 | 抓取通过；推送需真实凭据 | 真实网络抓取/入库已验证；推送链路用本地 Mock 验证，真实接收需配置渠道 |
| 再次执行不产生重复推送 | 通过 | 内容不变时 `duplicate`，不调用模型、不推送；并发唯一约束另测 |
| 错误 URL 不崩溃，日志有错误记录 | 通过 | 自动化测试 + 日志检查 |
| `streamlit run app.py` 能看到目标与历史 | 通过 | 真实启动冒烟 + 截图 + AppTest |
| 大模型故障时正文截断降级，流程不中断 | 通过 | 本地 Mock 500/连接失败/401 测试；真实降级也已在无 `.env` 时验证 |

> 说明：仓库保持干净，不提交 `.env`、真实密钥、运行数据库与日志；验收截图和报告保留。首次使用请按“快速开始”填写 `.env`，再执行 `python main.py --once` 验证真实推送。

## 常见问题排查

### 安装与启动

- **`ModuleNotFoundError`**：确认在项目根目录执行，并使用 `python -m pip install -r requirements.txt` 安装到当前 Python；Windows 可用 `py -3.13 -m pip ...` 明确解释器。
- **Streamlit 组件参数报错**：确认 `streamlit --version >= 1.56`；旧版本不支持 `width="stretch"`、表格列 `alignment` 等参数。
- **`streamlit run app.py` 端口被占用**：`streamlit run app.py --server.port 8502`。
- **修改 YAML 后常驻进程没变化**：常驻 `main.py` 在启动时读取目标，需要重启；页面的手动抓取与历史读取会自动生效。
- **找不到 `.env`**：必须从项目根目录运行，或把 `.env` 放在项目根目录（与 `main.py` 同级）；程序基于自身路径定位文件，不依赖当前工作目录。

### 抓取

- **日志提示 HTTP 403/429**：目标站点可能限制访问；适当调大 `interval_minutes`，减少频率，或在目标 `headers` 中补充 `Referer`、`Accept-Language` 等；遵守站点 robots 与使用条款。
- **请求超时/连接失败**：检查网络/代理；适当提高 `HTTP_TIMEOUT`、减少 `HTTP_MAX_RETRIES` 或增大退避；`python.org` 等海外站点在部分网络下较慢，必要时更换目标或使用代理。
- **选择器未命中**：日志会有 `标题选择器...未提取到有效文本`/`正文选择器...回退` 警告；用 F12 重新确认选择器，或把选择器留空使用整页正文；如果页面主要靠 JS 渲染，抓到的静态 HTML 可能没有内容。
- **中文乱码**：抓取器已按 header/meta/apparent 编码优先识别；若页面由 JS 动态写入或被 CDN 压缩异常，可能仍无法正确解析。
- **内容每次都被判为更新**：页面包含时间戳、随机推荐位或广告；尽量用更精确的 `content_selector` 只圈定正文/列表，而不是整页。

### 大模型

- **一直使用降级摘要**：先看启动时的“配置检查”和日志。常见原因：`LLM_API_KEY` 为空、`base_url` 少了 `/v1`、模型名不支持、余额不足、401/403、429 限流。程序在失败时不会中断，而是降级并记录错误。
- **模型返回 404**：多数 OpenAI 兼容服务要求 `LLM_BASE_URL` 含版本路径，如 `https://api.deepseek.com/v1`；以服务商文档为准。
- **摘要超过 150 字**：提示词要求 150 字内，但不同模型服从度有差异；程序为保证链接完整不硬截断，可改用更强的模型、调整温度或缩短输入。
- **`max_tokens` 不被支持**：请换用支持 Chat Completions 的模型/服务；当前实现按主流兼容格式传入 `temperature` 与 `max_tokens`。

### 推送

- **目标配置了渠道却没收到**：检查启动摘要“推送渠道”是否为“未配置”；目标 `notify` 是否包含该渠道；日志中该渠道是 `skipped` 还是 `failed`；检查 `.env` 拼写、授权码、Webhook/Token 是否过期。
- **企业微信返回 `errcode` 非 0**：确认 Webhook 对应机器人仍在群内，未被移除；key 未过期；内容类型为 markdown；注意机器人频率限制。
- **邮件失败**：QQ/163 必须使用授权码而非登录密码；确认 SMTP 服务已开启；465 用 SSL、587 用 STARTTLS（`SMTP_USE_SSL=false` + `SMTP_USE_TLS=true`）；确认 `EMAIL_TO` 格式。
- **Server酱/PushPlus 失败**：检查 SendKey/Token 是否有效、是否被平台限流/封禁；接口返回非成功码时详情会截断记录在日志与页面结果中。
- **一个渠道失败会影响其他渠道吗**：不会；每个渠道独立捕获异常，记录仍保留在数据库。需要重发时可手动调整/删除记录或等待页面内容下一次变化（见“已知限制”）。

### 数据与界面

- **想清空历史**：停止程序后删除 `data/monitor.db`（以及同名 `-wal`/`-shm` 文件），下次启动自动重建；或只删除特定记录后重启。页面截图与验证数据不属于交付运行数据。
- **SQLite 被锁**：程序使用 WAL + 30 秒忙等待；避免用其他工具对数据库执行长事务或独占锁。
- **页面里看不到刚抓取的历史**：手动抓取完成后页面会自动 `st.rerun()`；如果是另一个终端里跑 `main.py`，点击侧边栏“刷新数据”。页面不自动轮询。
- **目标删除后历史还在**：设计如此：删除只修改 YAML，不删除 SQLite 历史；目标表会把仅存在于历史中的目标标为孤儿目标。
- **目标表“推送渠道”列被截断**：列宽有限；完整配置可在“目标管理”表单或 `monitors.yaml` 中查看。离线无凭据状态下列会显示多个“（未配置）”，属正常提示。

## 已知限制与可扩展方向

- **不执行 JavaScript**：只抓取服务器返回的 HTML；SPA/强 JS 渲染/登录后才可见的页面需要 Playwright 等浏览器自动化，未纳入当前范围。
- **推送失败不自动重发**：记录在推送前已入库并去重；如果所有渠道都在线失败，之后相同内容不会自动重发。可扩展为 outbox/推送状态表 + 重试队列（按 `(record_id, channel)` 记录，支持补发与幂等）。
- **页面改动需重启常驻进程**：Streamlit 修改 YAML 不影响已在运行的 `main.py`；可增加文件监听或数据库目标表实现热加载。
- **YAML 注释会被页面操作覆盖**：UI 使用 PyYAML 重写文件，保留字段但不保留注释/原始排版。
- **摘要长度**：由 Prompt 控制，未对模型输出硬截断（避免截断链接/结构）；不同模型可能输出略长。
- **第三方渠道能力差异**：不同服务商接口版本、免费额度、频率限制可能变化；可在 `notifier.py` 中扩展/替换实现。
- **单机 SQLite**：适合个人/小团队监控；多机部署需换 PostgreSQL 等数据库并处理任务去重与调度协调。

## 可用于简历的项目描述

> **网页监控 + AI 摘要推送平台**（Python 3.13 / SQLite / APScheduler / OpenAI 兼容 / Streamlit）
>
> 独立设计并实现面向招聘、新闻与消费价格场景的网页变化监控系统：支持多目标 CSS 选择器解析、SHA-256 内容去重、OpenAI 兼容大模型中文摘要、邮件与企业微信/Server酱/PushPlus 四渠道推送、APScheduler 独立间隔调度及 Streamlit 管理后台。针对真实网络波动与第三方服务不稳定，设计指数退避重试、404 等不可重试错误快速失败、大模型失败正文降级、渠道级故障隔离、SQLite 唯一约束并发去重与全新库并发初始化保护、YAML 原子写入与密钥脱敏；通过 231 个离线自动化测试（本地 Mock 服务）及真实网页/Streamlit 启动冒烟验证。

可展开的面试点：

- 为什么“先哈希去重再调用大模型”？如何避免并发下的重复推送？（唯一约束 + 幂等保存 + 入库先于推送）
- 为什么不用 `requests` 默认编码？中文页面编码如何识别？（ISO-8859-1 默认陷阱、meta/BOM/apparent 回退）
- 模型接口失败如何降级而不丢数据？重试哪些错误、不重试哪些？
- 多线程/多进程访问 SQLite 如何避免锁冲突？（WAL、busy_timeout、短事务、独立连接）
- 推送渠道如何隔离失败并脱敏？（统一 `ChannelResult`、逐渠道 try/except、detail 截断、密钥替换）
- 调度器如何避免任务堆积？（`max_instances=1`、`coalesce`、`misfire_grace_time`、单目标异常隔离）
- 如何验证没有真实密钥时系统仍然正确？（本地 Mock OpenAI/Webhook/SMTP，临时数据库，离线端到端测试）

---

详细验收记录、测试命令、真实环境结果与逐项需求对照见 [docs/verification.md](docs/verification.md)。

## 开源许可

本项目基于 [MIT License](LICENSE) 开源。欢迎通过 Issue 反馈问题或提交 Pull Request 改进。
