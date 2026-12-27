# 本地视频字幕生成工具

中文 | [English](README-EN.md)

从日语视频生成简体中文、繁体中文或实验性英文字幕。默认输出译文 SRT 和双语 ASS，也支持只生成日文 SRT。下载模型后，听写、对齐和翻译都在本地运行。

| 我想做什么 | 从这里开始 |
| --- | --- |
| **在 Windows 上安装、下载模型并生成第一份字幕** | **[Windows 绿色版使用手册](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md)** · [下载最新绿色版](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) |
| 在 Linux／WSL 上从源码运行 | [源码安装与模型下载](docs/INSTALL.md) |
| 批量处理、调整参数或复用中间结果 | [命令行用法](docs/CLI.md) · [配置与默认值](docs/CONFIGURATION.md) |
| 质量检查停在 99%，想知道程序还在做什么 | [查看当前步骤、任务日志和诊断信息](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md#进度停在-95-到-99-时怎么看) |
| 查看故障处理、模型对比或开发资料 | [全部文档](docs/README.md) |

## 桌面 GUI

Windows 绿色包内置 Python、FFmpeg 和 CUDA 运行库。从 `.7z.001` 解压后双击 `jp2zh-subtitle-tool.exe`，从“管理模型…”下载当前配置所需模型。绿色包根目录的 `INSTALL-CN.txt` 可离线查看。

![Windows 简体中文界面，选用 8 GiB 显存档位、按阶段处理整队列，并同时保存日文 SRT](docs/images/gui-zh-cn.png)

上图使用演示任务。v0.1.5 新增 **4 GiB 显存档位（试用）**，可用 Anime 听写日文，或搭配 GalTransl 7B 翻译中文。翻译主要由 CPU 计算，速度较慢。请先查看 [显卡要求与档位选择](docs/WINDOWS.md)。

## 命令行快速上手

安装依赖和模型后，在仓库根目录运行。默认使用 Anime Whisper 听写、WhisperSeg 切分、Qwen Forced Aligner 定时和 GalTransl 7B 翻译。[源码安装](docs/INSTALL.md) · [模型与语言组合](docs/BACKENDS.md)

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4"
```

默认把 `.zh-s.srt` 和 `.zh-s.ass` 写入 `outputs/`，并复制 ASS 到视频旁。音频和听写中间结果保存在 `work/`。Windows 手册和 CLI 文档都有按字幕用途查看的输出说明。

## 许可证

项目原创代码采用 MIT 许可证。第三方代码、依赖、FFmpeg 和模型权重各自适用相应条款。GalTransl 和 Sakura 模型有非商业用途限制。[MIT 许可证](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.md)
