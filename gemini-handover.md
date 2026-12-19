# llmautotel 项目交接记录

Gemini 于 2026-12-19 整理了交接记录。第 1 节和时间线前五项保留交接时的状态，第 6 项记录后续合并结果。

## 1. 交接时的环境与仓库

- **本地路径**：`/data1/llmautotel`（分支 `main`）
- **Git 远端**：`origin` → `https://github.com/69gg/llmautotel.git`
- 交接时本地 `main` 位于 `d24286a`，比 `origin/main`（`49d0764`）多两个提交（`fdb9348`、`d24286a`）。
- **生产服务器**：SSH 别名 `akizuki` / `llmautotel`（`103.52.153.233`）
  - 部署目录：`/opt/llmautotel/current`（非 git 仓库，软链到 `/opt/llmautotel/releases/...`）
  - 交接时线上服务使用 `20261215T135500Z-wecom`。
  - 历史部署方式：只发布 `src/`、`frontend/dist/`、`pyproject.toml`、`uv.lock`、`README.md`、`deploy/`，不含 `tests/`、前端源码、`docs/`

## 2. 主要演进时间线

1. **2026-11-21 ~ 11-22｜语音链路与云端 Realtime**
   - 接入 `Seed-Realtime` 与另外 4 家云端 Realtime 语音供应商（`dd821a9`、`96b40c4`）
   - 优化口语化与 BMW X5 发音、修复 Qwen Realtime 空会话开场（`88f5622`、`3d76bc2`、`1ba2e18`）
   - 记录语音 benchmark 与 A100 并发测试结果（`f18c12b`、`884bdc5`）

2. **2026-12-06｜展示账号、底噪、用量统计、并发**
   - `f76dc29` 同步了生产服务器上的业务知识库、客户档案、对话管理、外呼规则和相关测试。
   - 新增展示账号（`/api/me`）、用量统计（`/api/usage` / `UsagePage`）、环境底噪（`a635b65`、`ffa30ce`、`ab0551d`、`2dccb34`、`21cc35f`）
   - 提示词口语化与沉稳男声语气词调整（`4e7f877`、`6f89813`）
   - 支持多通并发会话与 SQLite busy timeout（`972c0c0`）

3. **2026-12-11 ~ 12-15｜SOP 工作台同步与前端合并（`49d0764`，已推 `origin/main`）**
   - 发现线上跑着 `20261211T142349Z-sop-workbench`，领先本地 `972c0c0` 一个未同步的「SOP 工作台」功能
   - 将远端后端同步到本地：`sop.py`、`brochure.py`、`sop_publish.py`、`main.py`、`knowledge.py`、`models.py`、`store.py`、`pyproject.toml`（新增 `python-multipart`）、`README.md`，并在本地执行 `uv lock` 补齐 `uv.lock`（`python-multipart 0.0.34`）
   - 项目组发来的 `frontend.zip`（与线上 `frontend/dist` SHA256 逐字节一致）是平行分叉版，缺本地的 `UsagePage`/账号/底噪功能；最终完成合并，同时保留了 SOP 工作台与 `UsagePage`/用量统计/底噪
   - 前端验证通过：`tsc -b`、12 个测试文件 / 87 个用例、`vite build` 全部通过
   - 后端历史遗留：当时跑测试为 `657 passed, 5 failed`（在干净的 `972c0c0` 上复跑同样失败，涉及 `test_cloud_realtime`、`test_seed_realtime`、`test_incoming_sessions`）

4. **2026-12-15｜企微（WeComPlease）集成**
   - `fdb9348`：新增 `src/llmautotel/wecom/`（`client.py`、`llm.py`、`service.py`、`settings.py`）、双通道 SOP/提示词、前端 `WeComPage.tsx` 与 `tests/test_wecom.py`
   - `d24286a`：增强企微白名单匹配，支持通过 `sender_id` 和缓存名片（`GET /v1/history/profile`）匹配微信号/别名/备注

5. **2026-12-17 ~ 12-19｜线上服务器直接修改**
   - 远端 `20261215T135500Z-wecom` 基于 `fdb9348`（不含 `d24286a`）部署，之后在服务器上直接改了 `src/llmautotel/`（15 个修改文件 + 3 个新增文件），主要包括三大块：
     - **企微可靠性与账号切换**：新增 `wecom/delivery.py`，改动 `wecom/client.py`、`wecom/service.py`、`main.py`（`/api/wecom/delivery`、`/api/wecom/account-switch`）
     - **语音性别检测**：新增 `gender.py`，接入 `models.py`、`voice.py`、`remote_voice.py`、`cloud_realtime.py`、`dialogue.py`、`seed_realtime.py`
     - **外呼线索（Lead）与话术**：新增 `lead.py`，接入 `store.py`、`sessions.py`、`main.py`（`/api/leads*`）、`prompts.py`、`sop.py`、`sop_publish.py`
   - `frontend/dist`、`pyproject.toml`、`README.md` 与本地一致；除 `wecom/settings.py`、`wecom/client.py`、`wecom/service.py` 与本地 `d24286a` 有双向分叉外，其余 12 个修改 + 3 个新增均无冲突

6. **2026-12-19｜合并线上代码并保留本地白名单功能（`888a33b`）**
   - 从 `akizuki` 上服务实际加载的 `/opt/llmautotel/current/src` 取回源码，在 `codex/akizuki-sync` 分支完成合并，再将本地 `main` 快进到 `888a33b`。
   - 企微投递队列保留了 `d24286a` 的发送者 ID 和缓存名片匹配逻辑。任务恢复和发送前都会复核最新名单，测试覆盖了队列重启和撤销授权。
   - 后端通过 780 项测试和 10 个子测试，前端通过 88 项测试。重新构建的三个前端文件与线上文件的 SHA-256 一致。详见[验收记录](docs/acceptance.md)。
   - 本次合并未重新部署生产服务。语音分类服务已纳入仓库，尚未在本机加载模型权重验证推理。
