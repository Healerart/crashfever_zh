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

## 多人维护

`main` 是正式版，只接受 PR，不直接 push。

```bash
# 每次改动
git switch main
git pull --ff-only
git switch -c feat/xxx        # 或 fix/xxx、data/xxx

# 修改后
uv run pytest -q tests/test_xxx.py   # 按需运行相关用例
git add <具体文件>
git commit -m "说明"
git push -u origin feat/xxx
```

然后在 GitHub 开 PR → 审查 → 合并 → 删除分支（仓库已开 `delete_branch_on_merge`，合并后远端分支自动删除）。

**分支要短命**：一个改动一个分支，当天开、当天合，不要在个人分支上攒几天改动再合并。

约定：

- 分支命名 `<人员>/<主题>`，例如 `healerart/serve-ui-guard`、`lin/qa-digits`，主题沿用 `feat/`、`fix/`、`data/` 的语义。
- 合作者权限：日常贡献者给 **Write**；需要管分支保护、合并设置、仓库描述的人给 **Maintain**；**Admin** 仅限仓库所有者。`main` 已开启 Ruleset（`protect-main`）。
- **合并权限**：Ruleset 要求 1 个有写权限者批准，但给 `Repository admin` 配了 `pull_request` 模式的 bypass —— **Admin 可自行合并自己的 PR，不必等第二人批准；但仍必须走 PR，不能直接 push `main`**。Maintain / Write 提交的 PR 仍需 1 次批准。
- 合并统一用 **squash**，`main` 保持线性历史。
- 共享词库 `data/release/` 由一个人最终合并；`data/staging/`、`edits.json` 只在本地，不共享。`terms.json` / `characters.json` 是整份重新生成的，两人同一天都要动词库时先排个先后，别各改一份等着合并。
- 冲突在自己的分支 `git rebase origin/main` 解决；`--force-with-lease` 只能用于自己的分支，绝不对 `main` 使用。
- 管理台的「提交并上传」只做 commit + push，不会自动创建 PR。
- 备份分支（如历史重写前留下的 `backup/...`）例外：验证稳定后再删，不要当长期分支用。

### 外部贡献（未加入协作者）

没被加为协作者的人**不能往本仓库推送任何分支**，但可以走 fork 提 PR，这条路当前对公众开放（仓库 public、`allow_forking` 开启、PR 创建策略为 `all`）：

1. fork `crashfever-tools/crashfever_zh` 到自己名下；
2. 在自己的 fork 里建分支、修改、`push`；
3. 向上游开 PR：`base` 选 `crashfever-tools/crashfever_zh:main`，`head` 选自己 fork 里的分支；
4. 维护者审阅、批准后合并。

要点：

- 外部 PR 的 `head` 会显示成 `<用户名>:<分支名>`，便于分辨来源。
- 外部人没有写权限，点不了 Approve，**最终合并权在维护者手上**，外部 PR 无法自行进入 `main`。
- 外部 PR 默认勾选「Allow edits by maintainers」，维护者可以直接修正其分支，不必退回让人重提。
- 要收紧这条通道：Settings 关闭 fork，或把 PR 创建策略限制为 `collaborators_only`。
- 本仓库未配置 CI；日后若启用 Actions，注意 fork 来的 PR 默认拿不到仓库 secrets。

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
