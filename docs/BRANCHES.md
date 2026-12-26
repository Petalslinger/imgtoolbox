# 功能分支计划

待办功能各自独立成支，从 `main` 切出，单独合并。
分支只是**脚手架**：创建时都指向 `main` 的同一个提交，代码在分支上再写。

## 策略

- **一律从 `main` 切**，不从别的功能分支切 —— 这样每条分支都能独立合并进 main，
  不会因为上游没合并而被卡住。
- **依赖靠约定，不靠拓扑**：有依赖的分支（如 `scan` 依赖 `undo`）可以并行开工，
  但合并顺序按下表的「合并顺序」来；上游功能落地后，下游分支先 `git rebase main`。
- **分支只放功能代码**：不碰 `.github/workflows/`、`.gitignore`、`requirements.txt`
  这类基础设施——那是 main 的事，避免每次都产生冲突。
- **尽量新增独立文件，少改共享大文件**。`web/js/sections.js`（25 KB）、
  `web/js/exporter.js`、`imgtoolbox_core.py` 是冲突高发区。新功能建议放
  `web/js/features/<名字>.js`，只在 `sections.js` 里加几行接入代码。
- **合并用 squash**：功能分支上的零碎提交压成一条，主干历史保持干净。
- 合并完删分支：`git push origin --delete <分支>`。

## 分支清单

| 分支 | 目标 | 依赖 | 主要动到的地方 | 规模 |
| --- | --- | --- | --- | --- |
| `feature/spec-vectors` | 把两端行为写进 `docs/SPEC.md`，抽 `tests/vectors/` 共享测试向量，Python 与网页版读同一批用例 | 无 | `docs/`、`tests/`、`web/selftest.html` | 2–4 人日 |
| `feature/undo` | 事务日志 + 一键撤销：原地处理前备份原文件，执行后可回滚 | 无 | 新增 `imgtoolbox_journal.py`；`imgtoolbox_core.py` 三处写盘入口；`imgtoolbox.py` 加按钮 | 4–6 人日 |
| `feature/web-rename-rules` | 网页版补齐 ④ 规则（自定义名单 / 文件夹名 / 页码补零 / 连续编号）与修改时间、拍摄时间排序 | 无（后端 API 已支持） | `web/js/rename.js`、`web/js/sections.js`、`web/js/pool.js` | 2–4 人日 |
| `feature/scan` | 扫描件处理：自动裁正、去黑边、灰度/白底 | 建议 `undo` 先落地 | `imgtoolbox_core.py` 新增 `ScanSpec`；`imgtoolbox.py` 扩「改分辨率」页 | 5–8 人日 |
| `feature/ocr` | 导出 PDF 时叠加 OCR 文本层，做成可搜索 PDF | 无（与 `scan` 可并行） | `imgtoolbox_core.py` 的 `build_pdf`；reportlab `setTextRenderMode(3)` | 3–5 人日 |
| `feature/pipeline` | 链式管线：改名 → 缩放 → 转格式 → PDF 一次跑完 | 建议 `undo` 先落地 | `imgtoolbox_core.py` 新增 `ChainSpec`；`imgtoolbox.py` 新分区 | 8–12 人日 |
| `feature/desktop-mode` | pywebview 壳 + 本地路径映射，让网页前端也能真正原地写回磁盘 | 无 | 新增 `imgtoolbox_desktop.py`；`web/js/backend.js` 扩展 | 3–5 人日 |
| `feature/dist` | 安装包与分发：Inno Setup 安装器、版本信息、图标、代码签名位 | 无 | 新增 `installer/`；4 个 `ImgToolbox*.spec` | 2–3 人日 |

## 进度

- `feature/undo`：**已合并进 main**（squash，提交 5e5099f）。
- `feature/spec-vectors`：**已完成** —— 已写出 [`docs/SPEC.md`](SPEC.md)、
  [`docs/DIVERGENCES.md`](DIVERGENCES.md) 与 `tests/vectors/` 共享测试向量，
  两端各跑一遍，结果不一致立刻暴露。
- `feature/web-rename-rules`：**进行中** —— 网页端补上 ④ 自定义名单 /
  文件夹名 / 页码补零，两端由共享向量校验一致。
- `feature/desktop-mode`：**进行中** —— 桌面模式启动器：原生「选择文件夹」，
  结果直接写回磁盘并保留相对目录结构。
- `main` 另有「内核出计划」改造：新增 `POST /api/plan`，网页端预览优先用内核计划。
- 其余分支尚未开始。

## 建议的合并顺序

```
第一批（无依赖，可并行）
  spec-vectors · undo · web-rename-rules · ocr · desktop-mode · dist
                              │
第二批（依赖撤销层）
                              └── scan
                              └── pipeline
```

`feature/undo` 排在第一批但**优先做**：它是扫描件、管线这些会改文件的功能的兜底，
先落地，其它分支写代码时才能放心地往前推。

## 常用命令

```bash
# 开新分支
git switch -c feature/xxx main

# 开发期间定期同步主干
git fetch origin && git rebase origin/main

# 收工：压成一条并合回主干
git switch main && git pull --ff-only
git merge --squash feature/xxx && git commit -m "feat: xxx"
git push origin main
git push origin --delete feature/xxx
```

主干推送后，GitHub Actions 会自动把 `main` 和所有分支镜像到 Gitee。
