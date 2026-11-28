# CrashFever 专项翻译与术语提炼 MCP 工作台

面向 **CrashFever（ALICE 世界观）** 的独立、轻量化、**100% 纯 MCP** 本地化工具包（零内部 LLM API、零密钥配置、零 Vue/FastAPI 重框架）。

无论你使用哪种支持 MCP 的 AI 客户端（云端模型或本地模型），拉取本仓库即可直接共享使用 CrashFever 权威词库、日语形态学切词匹配引擎、确定性 QA 守门与本地可视化管理台。

---

## 核心特性

- **100% 纯 MCP 架构（零 API Key）**：
  - `cf-translate-mcp`：翻译线 MCP（收件箱扫描、`task_id` 多分组状态机、前置剧情与代号提炼、实时切词匹配、确定性 QA 即时守门、双语产物增量落盘）；
  - `cf-extract-mcp`：术语提炼与词库维护 MCP（`task_id` 均衡切块、CrashFever 专项去噪提炼、程序自动抓取真实语境、草稿审定与权威发布）。
  - 任务状态机工具：`cf-extract-mcp` 提供 `init_extract_task` / `next_extract_step` / `submit_extract_step` / `get_extract_task` / `list_extract_tasks`；`cf-translate-mcp` 提供 `init_translate_task` / `next_translate_step` / `submit_profile_step` / `submit_translate_step` / `submit_audit_step` / `get_translate_task` / `list_translate_tasks`。
  - 切块领取：`next_extract_step` 现在按 `agent_id` 抢占式领取并返回 `claim_token`（默认 900 秒 TTL）；`submit_extract_step` 必须回传同一个 `claim_token`，避免多个子代理拿到同一块或错位提交。
  - 跨进程写入锁：多个 MCP 子代理（各自独立进程）并发调用时，任务 JSON、staging 批次和 revision 的写操作会通过 `data/runtime/mcp-write.lock` 串行化；一个 `task_id` 仍应由一个子代理独占推进。
  - 管理台体验：任务卡与命中报告弹窗提供「📂 打开文件夹」；权威词库分类新增「全部」筛选。
  - 完整 MCP 工具契约：每个工具的预期输入/输出见 [`docs/MCP使用说明.html`](docs/MCP使用说明.html)。
- **三大清晰分类 + 双层隔离**：
  - 权威词库收敛为 **`角色`**（本尊 + 聚合简称/爱称/外号/组合）、**`机制`**（色珠/技能/战斗原子词与非字面固定机制）、**`专名`**（ALICE 世界观组织/地名/道具/体系）；多义消歧作为独立属性。
  - 提炼产物默认进入「待确认」草稿，经人工审定发布后才进入「已确认」权威词库约束正文；翻译单元严格区分「待确认 / 有告警 / 已确认」。
- **CrashFever 专项日语切词匹配**：
  - 基于 SudachiPy，修复了片假名原子词边界（如 `ハートパネル`、`プロテクトブレイク`）与游戏自造片假名连写无缝拆分（如 `ボムドロップ`、`ダメパネブレイク`），同时严防单词腰斩误伤。
- **双击即开的统一本地管理台（`启动管理台.bat`）**：
  - 纯 Python 标准库托管，6 大标签页一体管理：**进度管理** / **提炼审定** / **权威词库** / **翻译对照** / **流程与提示词（交互式 SVG 泳道图 + 双栏联改）** / **同步与状态**，支持词库与原稿手动导入及后台数据自动追加实时刷新。

---

## 快速开始

环境要求：Python 3.12+ 与 `uv`。

```powershell
git clone https://github.com/Healerart/crashfver_zh.git
cd crashfver_zh
uv sync --extra dev
```

### 1. 打开本地管理台
双击项目根目录的 `启动管理台.bat`（或运行 `uv run cf-ui`），浏览器会自动打开 `http://127.0.0.1:8765`。

### 2. 在 AI 客户端接入双 MCP
将下面路径替换为你的本地仓库绝对路径：

```json
{
  "mcpServers": {
    "cf-translate": {
      "command": "uv",
      "args": ["--directory", "<你的仓库路径>", "run", "cf-translate-mcp"]
    },
    "cf-extract": {
      "command": "uv",
      "args": ["--directory", "<你的仓库路径>", "run", "cf-extract-mcp"]
    }
  }
}
```

### 3. 日常使用流程
1. 原稿（`.json` / `.md` / `.txt`）原样放进 `input/to_extract/`（待提炼）或 `input/to_translate/`（待翻译），也可在管理台网页直接手动上传导入；
2. 让 AI 通过 MCP 初始化获取 `task_id`，按步骤推进提炼或翻译；
3. 提炼任务完成时，原稿会按原相对目录自动复制到 `input/to_translate/`（保留子目录结构；目标已存在则跳过），可直接用于正文翻译；
4. 在管理台实时查看进度、审定发布词库、复核译文并按需导出（`txt` / `md` / `json` / `html`）。

---

## 仓库目录速览

| 目录 / 文件 | 说明 |
| :--- | :--- |
| `rules/` | 5 份 CrashFever 专项提示词与风格规范（提炼、风格指南、剧情提炼、多分组翻译、可选跨组终审） |
| `data/release/` | 共享权威词库（`characters.json`、`terms.json`、`manifest.json`） |
| `input/` | 本地只读收件箱（`to_extract/`、`to_translate/`，个人原稿不入库） |
| `src/cf_translate/` | 纯 MCP 核心引擎、双线状态机、切词匹配、确定性 QA 与本地管理台 |
| `docs/架构与使用规范.html` | 完整离线架构与接口规范文档 |
| `docs/MCP使用说明.html` | 两个 MCP 的全部工具、预期输入/输出与状态机契约 |
| `启动管理台.bat` | Windows 一键启动本地管理台 |
