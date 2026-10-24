# ImgToolbox

Windows 桌面小工具：批量按模板重命名图片、批量缩小分辨率、合成 PDF。
界面用标准库 tkinter，图像用 Pillow，PDF 用 reportlab。只处理 JPG / PNG。

## 运行

```bat
pip install -r requirements.txt
python imgtoolbox.py
```

## 行为约定

- **源文件只读**：处理结果写入输出位置，源图片不会被修改或删除。
- **输出文件夹留空**：每张图写入它所在文件夹下的 `handled`；再次导入
  上层文件夹时会自动跳过 `handled`，不会把成品当源图。
- **重命名 = 另存副本**：模板决定输出文件名，支持
  `{name}` `{ext}` `{n:000}` `{date:%Y%m%d}` `{exifdate}` `{w}` `{h}`。
  模板里的 `{ext}` 只负责占位，最终扩展名由“输出格式”决定。
- **限制宽度**：按目标宽度等比缩小，高度自动计算，竖图横图都以宽度为准；
  也可以改用“按百分比”缩放。
- **只缩小，不放大**：任何模式都不会放大图片，尺寸已经小于目标时保持原尺寸。
- **冲突先拦截**：模板重名、目标与源文件同名、输出文件已存在时，预览中会标红，
  不能直接执行；勾选“覆盖输出位置中的同名文件”后才允许覆盖旧文件。
- **尽量少重编码**：尺寸和格式都不变时直接复制原文件，保留原始画质。
  需要重编码时保留 EXIF、ICC 色彩配置和 DPI，并按 EXIF 方向摆正。
- **8 线程并行处理**：图片处理阶段最多同时跑 8 张；PDF 页序仍按预览顺序合成。
- **Windows 高 DPI**：启动时启用 per-monitor DPI 感知，字体、窗口和列表尺寸按显示器
  缩放；这样 125% / 150% 缩放下文字保持清晰，不会被系统位图拉伸。
- **PDF**：页宽取所有图片中最宽的那张，较窄的图等比放大到该宽度，页高随图片比例变化，
  不再套 A4、没有白边；透明 PNG 不会变黑底，按 EXIF 方向排版。
  PDF 路径留空时，生成到输出位置的 `album.pdf`（输出位置也留空时取第一张图的 `handled`）。

## 目录结构

| 文件 | 作用 |
| --- | --- |
| `imgtoolbox.py` | 界面、后台任务调度、预览/执行流程 |
| `imgtoolbox_core.py` | 纯逻辑：命名模板、输出计划、缩放编码、PDF |
| `tests/` | 单元测试与 GUI 预览冒烟测试 |

预览和实际写入使用同一份 `PlanItem.target`，不会再出现“预览显示 A、实际写 B”。

## 测试

```bat
python -m unittest discover -s tests -v
```

## 打包 exe

在项目目录、已安装依赖的 Python 环境里执行：

```bat
python -m pip install --upgrade pyinstaller
python -m PyInstaller --noconfirm --clean --windowed --onefile --name ImgToolbox imgtoolbox.py
```

生成 `dist\ImgToolbox.exe`。

- 如果命令行里的 `python` 不是项目环境，用完整路径，例如
  `"C:\Users\asus\anaconda3\envs\imgtoolbox-app-pyver\python.exe"`。
- `--onefile` 方便分发，但每次启动都要先解压，启动比 `--onedir` 慢；想启动快用：
  `python -m PyInstaller --noconfirm --clean --windowed --onedir --name ImgToolbox imgtoolbox.py`，
  然后分发 `dist\ImgToolbox\` 整个文件夹。
- 第一次打包或排查启动失败时，把 `--windowed` 换成 `--console`，运行生成的 exe 看报错。
- 有图标时加 `--icon app.ico`。
- 未签名的 exe 可能触发 Windows SmartScreen；onefile 偶尔也会被杀毒软件误报。
- 如果提示 reportlab / PIL 模块缺失，再补 `--collect-all reportlab` 或 `--collect-all PIL` 重新打包。

## 已知限制

- 不支持 HEIC / WebP / GIF 等格式。
- 超过 Windows 260 字符的路径可能失败。
- “取消”在当前文件处理完后生效；PDF 合成阶段暂不可中断。
- 中途取消或出错不会删除已经生成的文件，也不会回滚输出目录。
- 勾选覆盖时是直接写入目标文件；如果处理中途崩溃，该文件可能不完整。
- 在 DPI 缩放不同的显示器之间拖动窗口后，界面不会实时重排，重启程序即可。
