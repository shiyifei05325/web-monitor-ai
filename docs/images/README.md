# 界面截图说明

| 文件 | 内容 |
| --- | --- |
| `dashboard.png` | **演示数据**完整页面（1760 × 3078）：系统状态、顶部指标、立即抓取与结果面板、监控目标、抓取历史、目标管理、页脚；路径已脱敏 |
| `dashboard-overview.png` | **演示数据**首屏（1760 × 1500）：侧边栏、顶部指标、立即抓取结果与监控目标表格；路径已脱敏 |
| `dashboard-overview-pdf.png` | `dashboard-overview.png` 的副本，专用于 `docs/网页监控与AI摘要推送-项目讲解.pdf` 的 P.11（路径已脱敏） |
| `dashboard-live.png` | **真实运行**首屏（1760 × 1600）：`streamlit run app.py` 使用项目真实 `monitors.yaml` 与真实 `data/monitor.db` 时的页面；当时未创建 `.env`，因此处于降级模式（正文摘录摘要、仅入库不推送）；记录为真实运行数据，本机路径已脱敏 |

## 演示数据说明（重要）

- `dashboard.png` 与 `dashboard-overview.png` 使用**演示数据**生成，**不是真实抓取结果**：通过临时数据库与演示配置（大模型、邮件、企业微信、Server酱、PushPlus 均填写演示占位值）驱动真实的 `app.main()` 渲染页面，未使用项目 `data/monitor.db` 中的真实记录。
- 发布前已对全部截图的侧边栏/页脚本机路径做脱敏替换（改为 `C:\projects\web-monitor-ai\...` 示例路径或项目相对路径），其余界面内容保持不变；原始截图不进入版本库，仓库与讲解 PDF 均不包含本机用户名与个人目录。
- 截图中的抓取记录标题统一带 `【演示数据】` 前缀；「最近一次抓取结果」面板为演示用的模拟结果（1 条「已更新」、1 条「内容未变化」），用于展示结果卡片与各渠道推送状态的样式。
- 截图中侧边栏与页脚显示的是脱敏后的示例路径；实际通过 `streamlit run app.py` 运行时，页面会显示项目自身的 `data/monitor.db`、`logs/monitor.log` 与 `monitors.yaml` 路径。
- 真实抓取数据请以本地运行 `python main.py --once` / `python main.py` 后页面显示的内容为准。

## 真实启动冒烟

在项目根目录执行：

```powershell
streamlit run app.py --server.headless true --server.port 8611 --browser.gatherUsageStats false
```

使用无头 Edge（Playwright）打开 `http://127.0.0.1:8611`：HTTP 200，页面标题 `网页监控 + AI 摘要推送` 正常出现，页面无 Python traceback，浏览器控制台无错误。
`dashboard-live.png` 即该次真实启动时截取的页面（当时本地数据库已有 4 条抓取记录；未创建 `.env`，所以侧边栏显示配置缺失提示，页面按降级模式运行）。
