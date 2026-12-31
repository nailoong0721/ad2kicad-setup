# AD2KiCad v8 中文向导

在 Windows 上整理从 Altium Designer 导入 KiCad 的工程。向导会按图纸层级整理文件，优先复用原始 Altium 库中的符号和封装，并配置 Node.js、kicad-happy、KiCAD MCP 和 EasyKiConverter。

**[下载 AD2KiCad v8 中文向导](https://github.com/nailoong0721/ad2kicad-setup/releases/download/v8-20261228/AD2KiCad_Setup_20261228_v8.zip)** · [使用教程](docs/article.zh-CN.md) · [网站原文](https://nailoong0721.com/posts/ad2kicad-setup/)

## 第一次使用

1. 安装完整的 Windows 版 KiCad 9 或 10，保留自带 Python 和标准封装库。用 KiCad 导入 Altium 工程并保存。
2. 复制整个工程，关闭正在编辑副本的 KiCad 窗口。把工具包完整解压到一个新的可写目录。
3. 双击 `Setup-AD2KiCad.cmd`，选择 `kicad-cli.exe` 和工程副本。如果另有 `.SchLib` 或 `.PcbLib` 文件，可在向导中选择原库目录。
4. 确认项目库名、工具目录和配置位置。首次安装或修复依赖需要联网，也会更新当前用户的 Codex 配置。
5. 打开工程副本，在 `01_Lib` 查看生成的库，在 `_ad2kicad_work` 查看映射和验证报告。请另行检查原工程已有的电气问题。

## 旧工程升级

升级时请保留整个 `_ad2kicad_work` 目录及输入快照。v8 会比对上次的输出，识别 KiCad 保存时对图页顺序、实例关联等内容的调整。发现无法识别的设计修改时，先保留副本并核对差异。

2026 年 12 月 28 日的修订兼容了 kicad-happy 新旧两种解析器目录，也修正了封装禁布区首尾顶点重合时的几何比较。详见 [v8 升级说明](RELEASE-NOTES-20261209-v8.zh-CN.md) 和 [原库复用说明](RELEASE-NOTES-20261209.zh-CN.md)。

## 下载校验

- 文件为 `AD2KiCad_Setup_20261228_v8.zip`，共 223,543 字节。
- SHA-256 为 `fb92870aa99781c66c032be9fa1698c23c19b2cf4d2319c34d93181f93ff586b`。
- [分发清单](DISTRIBUTION-SHA256.json)记录包内 58 个文件的大小和校验值。仓库中的分发文件与 ZIP 内容一致。[原始使用说明](README-TRANSFER.zh-CN.md)等随包文档中仍有 v7 的旧文件名，下载时请以本页的 v8 为准。
