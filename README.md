# CrashFever 翻译与术语提炼工作台

面向 **CrashFever** 的本地化工具包：AI 通过 MCP 提炼术语、翻译正文。

> **非官方项目**：本项目为粉丝自发制作的第三方工具，与 WonderPlanet Inc. 及 Crash Fever 官方无任何关联，未获其授权或认可。游戏名称、角色名、术语等知识产权归原权利人所有。

---

## 功能

- **术语提炼**：从角色图鉴、剧情、关卡等原稿提取角色名、机制词与专名，自动附带原文语境，产出待审草稿。
- **正文翻译**：先提炼剧情档案，再分组翻译；实时匹配已发布词库，逐句执行术语漏译、数字、占位符等确定性 QA。
- **快速翻译**：`quick_translate` 直接吃一段文本，不建任务，返回命中术语与拼好的翻译提示词，适合临时贴一句台词问怎么翻。
- **人工审核**：草稿批准后才约束翻译；历史词库在草稿副本里编辑，确认后整体回写。
- **本地管理台**：进度、提炼审定、翻译词库、翻译对照、提示词、同步六个页面，支持导入原稿与词库、批量操作、导出译文。
- **纯 MCP 接入**：两个服务共 9 个工具（提炼 4 + 翻译 4 + 快速翻译 1），任意支持 MCP 的客户端都能驱动。

---

## 快速开始

需要 **Python 3.12+** 与 **uv**。

```powershell
git clone https://github.com/crashfever-tools/crashfever_zh.git
cd crashfever_zh
uv sync --extra dev
```

双击 `启动管理台.bat`，浏览器打开 `http://127.0.0.1:8765`。

在 AI 客户端接入两个 MCP 服务，把 `<你的仓库路径>` 换成仓库绝对路径：

```json
{
  "mcpServers": {
    "cf-extract": {
      "command": "<你的仓库路径>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "cf_translate.mcp_extract"],
      "cwd": "<你的仓库路径>",
      "env": { "CF_PROJECT_ROOT": "<你的仓库路径>" }
    },
    "cf-translate": {
      "command": "<你的仓库路径>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "cf_translate.mcp_translate"],
      "cwd": "<你的仓库路径>",
      "env": { "CF_PROJECT_ROOT": "<你的仓库路径>" }
    }
  }
}
```

> 不要用 `uv run cf-extract-mcp` 启动：`uv run` 会重建环境，管理台运行时可能报 `os error 5`，客户端显示 `server is disconnected`。

接入后让 AI「列一下提炼任务 / 翻译任务」，能返回空列表即连通。

### 使用流程

1. 原稿放进 `input/to_extract/`（待提炼）或 `input/to_translate/`（待翻译），也可在管理台上传；
2. 让 AI 初始化任务并推进提炼或翻译；
3. 提炼完成后原稿自动复制到 `input/to_translate/`；
4. 在管理台审定词库、复核译文并按需导出。

---

## 目录

| 目录 / 文件             | 说明                     |
| :------------------ | :--------------------- |
| `rules/`            | 提炼、风格、剧情档案、分组翻译、快速翻译五份提示词规范 |
| `data/release/`     | 已发布词库，翻译唯一读取的数据目录      |
| `data/staging/`     | 待审定草稿，本地流转、不入库         |
| `input/`            | 本地原稿收件箱                |
| `src/cf_translate/` | 状态机、切词匹配、QA 与管理台       |
| `docs/`             | MCP 工具契约与架构规范          |
| `启动管理台.bat`         | 一键启动管理台                |

---

## 文档

- 工具输入输出与状态机：[`docs/MCP使用说明.html`](docs/MCP使用说明.html)
- 架构与数据流：[`docs/架构与使用规范.html`](docs/架构与使用规范.html)
- 维护与协作约定：[`CONTRIBUTING.md`](CONTRIBUTING.md)
