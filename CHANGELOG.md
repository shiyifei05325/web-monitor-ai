# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] - 2026-12-19

### 新增

- MIT 开源许可证（`LICENSE`）。
- GitHub Actions 持续集成（`.github/workflows/ci.yml`）：在 Windows + Python 3.13 环境下自动安装依赖并运行全部 231 个离线测试。
- 英文简介 [`README.en.md`](README.en.md)，README 顶部新增 CI、许可证、Python 版本与测试数量徽章。
- Issue 模板（Bug 反馈、功能建议）与 Pull Request 模板。
- `.gitattributes`（统一行尾、声明二进制文件）与 `.editorconfig`（统一编码与缩进）。
- README「持续集成（CI）」小节与「开源许可」小节。

### 变更

- README 目录结构补全 `LICENSE`、`CHANGELOG.md`、`README.en.md`、`.github/` 与 `tests/test_storage_fresh_init.py` 等条目。

## [1.0.0] - 2026-12-16

### 新增

- 首个公开版本：多目标 CSS 选择器抓取、SHA-256 内容去重、OpenAI 兼容大模型中文摘要、邮件 / 企业微信 / Server酱 / PushPlus 四渠道推送、APScheduler 调度与 Streamlit 管理界面。
- 231 个离线自动化测试（含 22 个独立端到端验收用例）、独立验收报告 `docs/verification.md`、16 页项目讲解 PDF。
- 修复独立验收发现的 2 个 P2 问题：`streamlit` 最低版本调整为 `>=1.56`；全新 SQLite 数据库并发首次初始化不再偶发 `database is locked`。