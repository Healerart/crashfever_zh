# 维护与协作

面向仓库维护者与外部贡献者。项目的功能与使用说明见 [`README.md`](README.md)。

## 分支模型：短命分支 + 随时合并

`main` 是正式版，**只接受 PR，不直接 push**。一个改动一个分支，当天开、当天合，不要在个人分支上攒几天改动再合并。

```bash
# 每次改动
git switch main
git pull --ff-only
git switch -c healerart/xxx     # 命名见下

# 修改后
uv run pytest -q                # 按需运行相关用例
git add <具体文件>
git commit -m "说明"
git push -u origin healerart/xxx
```

然后在 GitHub 开 PR → **本地审核** → 合并 → 分支自动删除。

## 合并流程：先拉本地审核，再合并

**任何 PR 都不允许"开完就合"**，包括 Admin 自己的。固定顺序：

1. 推送分支、开 PR；
2. **把 PR 分支拉到本地**，让维护者按真实文件审阅（不是只看 diff 页面）；
3. 维护者确认可以合并，才执行合并；
4. 合并后同步 `main`，删掉本地分支。

```bash
# 2. 拉到本地
git fetch origin
git switch -c review/pr-11 origin/healerart/schema-ambiguous-regex
# ...在编辑器里看实际文件、必要时本地跑一遍...
git switch main

# 3. 审阅通过后再合并（GitHub 页面点 Merge，或用 API）
```

为什么必须落到本地看：

- diff 页面看不到上下文，容易被截断的 hunk 骗过去；
- 词库类改动（`data/release/*.json`）要在落盘后的真实 JSON 里查条目，diff 视图读不出来；
- 提交前应在本地跑一遍 `uv run pytest -q`，确认改动没破坏已有用例。

> 2026-12-05 的教训：PR #9、#10 是维护者本人审完直接合并的，没有留出人工审核环节，被指出后才补上这条流程。

## 约定

- **分支命名** `<人员>/<主题>`，例如 `healerart/serve-ui-guard`、`lin/qa-digits`，主题沿用 `feat/`、`fix/`、`data/` 的语义。
- **合并方式**统一用 **squash**，`main` 保持线性历史；每次合并生成一个带 `(#N)` 后缀的提交，便于反查。
- **合并后删分支**：仓库已开 `delete_branch_on_merge`，远端分支在合并时自动删除。
- **冲突**在自己的分支用 `git rebase origin/main` 解决；`--force-with-lease` 只能用于自己的分支，绝不对 `main` 使用。
- **共享词库** `data/release/` 由一个人最终合并；`data/staging/`、`edits.json` 只在本地，不共享。`terms.json` / `characters.json` 是整份重新生成的，两人同一天都要动词库时先排个先后，别各改一份等着合并。
- **备份分支**（如历史重写前留下的 `backup/...`）例外：验证稳定后再删，不要当长期分支用。
- 管理台的「提交并上传」只做 commit + push，**不会自动创建 PR**。

## 权限分级

| 角色 | 适用范围 |
| :--- | :--- |
| **Write** | 日常贡献者。可推非 `main` 分支、可开 PR、可批准他人的 PR |
| **Maintain** | 需要管分支保护、合并设置、仓库描述的人 |
| **Admin** | 仅限仓库所有者，可改仓库设置与 Ruleset |

当前成员：`Healerart`（Admin）、`linyuanhongfeng`（Maintain，组织外部协作者）。

## `main` 的保护规则

Ruleset `protect-main` 生效于 `main`：

- 禁止删除、禁止非快进更新
- 更新必须走 **PR**
- PR 需 **1 个有写权限者批准**
- 为 `Repository admin` 配了 **`pull_request` 模式**的 bypass：Admin 可以自行合并自己的 PR，不必等第二人批准；**但仍必须走 PR，不能直接 push `main`**
- Maintain / Write 提交的 PR 仍需 1 次批准

## 外部贡献（未加入协作者）

没被加为协作者的人**不能往本仓库推送任何分支**，但可以走 fork 提 PR。这条路当前对公众开放：仓库 public、`allow_forking` 开启、PR 创建策略为 `all`。

1. fork `crashfever-tools/crashfever_zh` 到自己名下；
2. 在自己的 fork 里建分支、修改、`push`；
3. 向上游开 PR：`base` 选 `crashfever-tools/crashfever_zh:main`，`head` 选自己 fork 里的分支；
4. 维护者审阅、批准后合并。

- 外部 PR 的 `head` 显示成 `<用户名>:<分支名>`，便于分辨来源。
- 外部人没有写权限，点不了 Approve，**最终合并权在维护者手上**。
- 外部 PR 默认勾选「Allow edits by maintainers」，维护者可直接在其分支上修正，不必退回重提。

## 两个仓设置项：想收紧时怎么改

这两条是 GitHub 上的**开关**，不是代码里的东西，平时不需要动。

**关闭 fork** —— Settings → 取消勾选 `Allow fork of this repository`。关掉后别人无法复制这个仓库，自然也就没有 fork PR 这条路，等于闭门自用。

**PR 创建策略改为 `collaborators_only`** —— 同一页把 Pull request creation 从 `All` 改成 `Collaborators only`。fork 仍然存在，但外人**提不了 PR**，改完也送不回来。

> 目前 `forks_count = 0`，还没有任何外部人参与过，保持开放的成本为零。

## 关于 CI

**本仓库没有配置 GitHub Actions**，没有自动测试、没有构建流程，所以下面这一条现在完全不适用，只是提前记一笔：

哪天配了 Actions 要注意——「从 fork 来的 PR」跑的是外人写的代码，GitHub **默认不把仓库的 secrets 交给它**（否则外部可以在 PR 里把 token 打印出来偷走）。结果是这类 PR 的自动检查可能缺密钥、跑不完整。当前仓库也没有配置任何 secrets，确实无影响。