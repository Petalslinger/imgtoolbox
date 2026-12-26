# ImgToolbox

批量重命名、改分辨率、转格式、导出 PDF —— 一个仓库，两套界面，共用一套 Python 内核。

| 形态 | 启动方式 | 说明 |
| --- | --- | --- |
| **桌面版** | `python imgtoolbox.py` 或打包 exe | tkinter 界面；**可原位复写**；①–④ 完整规则；EXIF/ICC 透传；可撤销 |
| **网页版** | 双击 `web/index.html` | **零依赖、免安装、跨平台**；现代界面与拖拽排序；输出 ZIP / PDF |
| **合并形态** | `python imgtoolbox_web.py` | 网页版的界面 **+** Python 内核的处理能力，同一套规则语义 |
| **桌面模式** | `python imgtoolbox_desktop.py` | 网页界面 + Python 内核 + 原生「选择文件夹」：结果**直接写回磁盘**（保留目录结构），不用下载 ZIP |

内核 `imgtoolbox_core.py` 把**计划与执行分开**（`plan_*` 是纯函数，界面只是计划的渲染器），
写盘一律先写同目录临时文件再 `os.replace` 原子替换。

规则的完整定义见 [`docs/SPEC.md`](docs/SPEC.md)，两端差异见
[`docs/DIVERGENCES.md`](docs/DIVERGENCES.md)，网页版说明见 [`web/README.md`](web/README.md)。

## 快速开始

```bat
pip install -r requirements.txt
python imgtoolbox.py        :: 桌面版
python imgtoolbox_web.py    :: 网页前端 + Python 内核
python imgtoolbox_desktop.py :: 同上，但多一个「选择文件夹」，结果写回磁盘
```

只处理 JPG / JPEG / PNG / WebP。

## 四个分区

四个分区共用左侧文件池，但**参数互相独立**（在「改分辨率」里设了宽度，切到「导出 PDF」
导出的仍是当前磁盘上的原图），一次只执行一个分区。

| 分区 | 做什么 | 原位复写时 |
| --- | --- | --- |
| **批量重命名** | 只改文件名 | 直接重命名源文件 |
| **改分辨率** | 只改尺寸 | 用缩放后的图片覆盖源文件 |
| **转格式** | 只换编码，可选改后缀 | 覆盖源文件；改后缀时删除旧文件 |
| **导出 PDF** | 按文件池顺序合并为一份 PDF | 不适用，写入单独的 PDF 文件 |

**文件池**：添加图片 / 文件夹（可选递归，自动跳过 `handled` 子目录）；勾选决定处理哪些；
双击某行可预览；**顺序 = 导出顺序**；排序支持文件名（数字感知 / 字典序）、修改时间、拍摄时间、手动排序。

**① 批量重命名**：①查找替换 → ②加前缀 → ③重新编号依次叠加；
④自定义名单 / 文件夹名 / 页码补零 / 连续编号是替代 ① 的入口。
正则用 Python 语法，替换串可用 `\1` 或 `$1` 引用分组。
**重名一律拦截**，同名文件绝不会被悄悄覆盖；支持仅大小写变化与 a↔b 互换
（执行时先全部改成同目录临时名，再改成目标名）。

**② 改分辨率**：按宽度 / 按高度 / 按百分比，只填一个方向，另一方向按比例算，不会拉伸变形；
默认禁止放大；**尺寸不变的文件直接跳过、不重新编码**；重采样用 LANCZOS，
保留 EXIF / ICC / DPI 并按 EXIF 方向摆正；只改尺寸、不改编码（以文件真实格式为准）。

**③ 转格式**：PNG / JPEG / WebP 互转，JPEG 与 WebP 可设质量（默认 92）；
转 JPEG 时透明区填白底；可选择是否跟着改后缀；原位改后缀时目标位置已有其它文件会拦截。

**④ 导出 PDF**：一图一页，页序 = 文件池顺序；默认统一页面宽度（取最宽一张等比缩放，各页等宽）；
**1 像素 = 1 pt**，不套 A4、不加白边；JPEG 原样直通嵌入，PNG / WebP 默认转 JPEG（质量 92），
取消后用 Flate 无损写入；输出路径留空时默认写到第一张图所在文件夹的 `<文件夹名>.pdf`。


## 输出方式与撤销

底部的「输出方式」对前三个分区生效：

- **原位复写（默认）**：直接修改源文件，执行前弹窗确认一次。写入先落 `.imgtoolbox-*.tmp`
  再原子替换，中途崩溃不会留下半张图。勾选「保留备份以便撤销」（默认开）后，
  写盘前会把原文件复制到 `%LOCALAPPDATA%\ImgToolbox\undo\`，完成后底部出现
  「撤销上次操作」可整体还原；代价是额外占一份原文件的磁盘空间。
  关掉这个勾选后，改名仍可撤销（改名不需要备份），但内容改写不可撤销。
- **另存到文件夹**：源文件只读；文件夹留空时写进源目录的 `handled` 子目录；
  输出位置已有同名文件时，需要勾选「覆盖同名文件」。

## 安全边界

- 原位复写**不会覆盖无关文件**：重命名的目标必须不存在，或由本批次其它文件让出；
  转格式改后缀时，目标必须是自己改的新名字。
- 单张图片失败只影响该张，其它继续，完成后汇总失败列表。
- 「取消」在当前图片处理完后生效；取消或出错不会自动回滚已写入的文件，可手动撤销。
- 不支持 HEIC 与 GIF 动图；超过 Windows 260 字符的路径可能失败。

## 桌面模式：把结果写回磁盘

浏览器拿不到本地路径，所以纯网页模式只能下载 ZIP。`imgtoolbox_desktop.py`
补上了这一块：它在主线程弹原生「选择文件夹」对话框，前端通过
`/api/pick-folder` 拿到路径，之后执行时结果直接写到那个文件夹里，
并保留导入时的相对目录结构（`相册/子目录/新名字.jpg`）。

```bat
python imgtoolbox_desktop.py --output D:\相册\成品
```

## 目录结构

| 文件 | 作用 |
| --- | --- |
| `imgtoolbox.py` | 桌面版界面：文件池、任务调度、四个分区的预览与执行 |
| `imgtoolbox_core.py` | **共享内核**：重命名规则、输出计划、缩放/转格式、原子写入、PDF |
| `imgtoolbox_journal.py` | 事务日志与撤销：备份原文件、记录改动、逆序还原 |
| `imgtoolbox_server.py` | 本地处理服务：把内核开放给网页前端 |
| `imgtoolbox_web.py` | 启动器：起服务并打开浏览器，即「网页前端 + Python 内核」 |
| `imgtoolbox_desktop.py` | 桌面模式启动器：多一个原生「选择文件夹」，结果写回磁盘 |
| `web/` | 网页版：`index.html` + `js/` + `css/` + `selftest.html` |
| `docs/` | [SPEC](docs/SPEC.md) 行为规格、[DIVERGENCES](docs/DIVERGENCES.md) 差异、[BRANCHES](docs/BRANCHES.md) 分支计划 |
| `tests/` | 核心、界面、撤销、服务端与共享测试向量 |
| `ImgToolbox*.spec` | PyInstaller 打包配置（单文件 / 目录 / 调试 / 管理员） |

## 开发

```bat
python -m unittest discover -s tests -v    :: 全部单元测试
node web/tests/vectors-check.js            :: 网页端跑共享测试向量
node web/tests/backend-check.js http://127.0.0.1:8788   :: 前端 ↔ 后端契约
```

- 两端行为以 `docs/SPEC.md` 为准；改规则要同时更新 `tests/vectors/`，
  再跑 `python tools/sync_vectors.py` 重新生成 `web/vectors.js`。
- 功能分支的范围、依赖与合并顺序见 [`docs/BRANCHES.md`](docs/BRANCHES.md)。

## 打包 exe

```bat
python -m pip install --upgrade pyinstaller
python -m PyInstaller --noconfirm --clean ImgToolbox.spec        :: 单文件
python -m PyInstaller --noconfirm --clean ImgToolboxOnedir.spec  :: 目录版，启动快
```

四个 spec 分别产出：单文件、目录版、带控制台（排错用）、管理员权限。
spec 里已经处理了 Conda 把 Tk / Pillow 依赖放在 `Library\bin` 的问题——
**不要绕过 spec 直接 `--onefile imgtoolbox.py`**，否则会漏掉 `tk86t.dll`、`libwebp*.dll`
等依赖，启动即报 DLL 缺失。单文件启动慢且偶尔被杀毒误报，日常分发推荐目录版。
未签名 exe 会触发 Windows SmartScreen 提示，这是正常的。

## 仓库与镜像

GitHub 是主仓，Gitee 是镜像，由 `.github/workflows/mirror-to-gitee.yml` 自动同步全部分支与标签。

| 仓库 | 地址 |
| --- | --- |
| GitHub（主仓） | `github.com/Petalslinger/imgtoolbox` |
| Gitee（镜像） | `gitee.com/SetsuMu/imgtoolbox-pyapp` |

分支：`main` 默认分支；`master` 是同提交的别名（保留旧链接）；
`gitee` / `web` 是合并前的状态留档。

镜像需要在 GitHub Secrets 里配 `GITEE_TOKEN`（Gitee 私人令牌，推荐）或
`GITEE_SSH_KEY`（只读部署公钥）；两个都没配时工作流会直接提示该做什么。

## License

MIT
