# MainPG 问题知识库（KB）

> 目的：把「每次遇到新问题都要大量检索」变成「先查一张目录表，几秒定位，并按标签联想同类问题」。
> 纯 Markdown，随 MainPG 仓库 `kb` 分支跨设备同步；任何编辑器 / AI / grep 都能读写。

## 目录结构

```
kb/
├─ README.md          ← 本文件：怎么用
├─ INDEX.md           ← 总目录（唯一检索入口，先查这里）
├─ tags.md            ← 标签字典（受控词表，联想靠它）
├─ issues/            ← 解决方案库：一个问题一个文件
├─ sessions/          ← 轮次记录：每次对话一条轻量记录
└─ scripts/
   ├─ kb-search.ps1   ← 关键字 / 标签秒查
   └─ kb-new.ps1      ← 按模板新建 issue 文件
```

## 使用流程

### 遇到新问题时
1. 先检索：`kb/scripts/kb-search.ps1 <关键词或 #标签>`，或直接打开 `INDEX.md` 按模块/标签扫一遍。
2. 命中已有条目 → 打开「详情」，复现环境与「关键解决路径」照抄，少走弯路。
3. 没命中 → 解决后用 `kb-new.ps1` 建 issue 文件，并在 `INDEX.md` 追加一行。

### 每一轮对话（收尾）
- 在 `sessions/` 记一条：本轮问题、关键解决路径、涉及文件、对应 issue 链接。
- 若产生了新问题或新方案 → 补 issue 文件 + `INDEX.md` 行。

## 约定（重要）

- **详情可双指向**：`INDEX.md` 的详情列可以指向 `kb/issues/*.md`，也可以直接指向已有的 `docs/*.md`——避免把已有文档再搬一份造成两份事实源。只有需要独立沉淀时才在 `kb/issues/` 新建。
- **INDEX 每行固定格式**：`日期 | 模块 | 现象关键词 | 根因/结论（一句话） | 标签 | 详情`。
- **标签**只用 `tags.md` 里的受控词，统一 `#` 前缀。
- **现象关键词**里保留原始报错关键字，方便以后 grep 命中。

## 跨设备同步（`kb` 分支）

本目录设计为随 MainPG 仓库的 `kb` 分支同步。首次在服务器仓库启用（**push 需用户明确同意**，见 `AGENTS.md`）：

```bash
git switch -c kb
git add kb
git commit -m "docs(kb): 初始化问题知识库"
git push -u upstream kb
```

其他设备读取：`git fetch && git switch kb` 即可；只读不写可 `git worktree add ../kb kb`。
