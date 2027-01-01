<div align="center">

# jp2zh-video-subs

**全本地运行的日语视频字幕生成工具**

从日语视频自动生成**简体中文、繁体中文、实验性英文字幕**或**纯日文 SRT**，默认输出译文 SRT 与双语 ASS。

**中文** | [English](README-EN.md)

[![Release](https://img.shields.io/github/v/release/chubbyk-uu/jp2zh-video-subs?label=release)](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20x64%20%7C%20Linux%20%7C%20WSL-informational)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)

[下载 Windows 绿色版](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) · [Windows 使用手册](docs/WINDOWS.md) · [源码安装](docs/INSTALL.md) · [命令行用法](docs/CLI.md) · [全部文档](docs/README.md)

</div>

---

模型下载完成后，音频切分、听写、时间轴对齐和翻译**全部在本地执行**，无需云端 API，也不会上传视频或字幕文本。

## 快速导航

| 我想做什么 | 入口 |
| --- | --- |
| **在 Windows 上开箱即用，生成第一份字幕** | [Windows 绿色版使用手册](docs/WINDOWS.md) · [下载最新绿色版](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) |
| 在 Linux / WSL 上从源码部署 | [源码安装与模型下载](docs/INSTALL.md) |
| 批量处理、自定义参数或断点续跑 | [命令行用法](docs/CLI.md) · [配置与默认值](docs/CONFIGURATION.md) |
| 对比 Anime / Qwen 与各翻译后端 | [模型与语言组合说明](docs/BACKENDS.md) |
| 进度停在 95%–99% 或遇到报错 | [排障指南](docs/TROUBLESHOOTING.md) · [查看当前步骤与日志](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md#进度停在-95-到-99-时怎么看) |

## 核心特性

- **双识别引擎 + 强制对齐**：默认使用 **Anime Whisper + WhisperSeg + Qwen3-ForcedAligner**，针对轻声与日语台词优化，并支持切换 **Qwen3-ASR-1.7B** 对比；对齐异常时自动回退 VAD 分段。
- **多目标语言与双语排版**：支持简体中文（**GalTransl 7B** / **Sakura 14B**）、繁体中文（OpenCC `s2t`）、实验性英文（**Sugoi 14B Ultra**）以及**仅日文 SRT**（跳过翻译模型）。默认生成译文上、日文下的双语 ASS，并可选按说话人性别着色。
- **桌面 GUI 与按阶段批量队列**：提供简体中文 / 繁体中文 / 英文界面，内置模型管理器、显存探测、术语表与 OpenCC 设置；支持**按阶段处理整队列**，同一阶段复用模型并可配置音频提取并发数。
- **显存分档与安全续跑**：覆盖 12+ / 10 / 8 / 6 / **4 GiB（试用）** 显存档位；启动与切换模型前自动校验 CUDA 可用显存，支持断点续跑、输入/模型指纹校验与复核报告。
- **质量检查与隐私诊断**：可选输出结构与风险质检报告、术语与复核清单；支持复制脱敏诊断信息（不含路径、字幕正文或原始日志）。

## 桌面 GUI（Windows 绿色版）

Windows 绿色包已内置 **Python、FFmpeg 和 CUDA 运行库**。下载并解压全部分卷（从 `.7z.001` 开始）后双击 `jp2zh-subtitle-tool.exe`，在“**管理模型…**”中下载当前配置所需的模型即可使用。离线说明见包内根目录的 `INSTALL-CN.txt`。

![Windows 简体中文界面，选用 8 GiB 显存档位、按阶段处理整队列，并同时保存日文 SRT](docs/images/gui-zh-cn.png)

> 截图为演示任务。v0.1.5 新增 **4 GiB 显存档位（试用）**，支持 Anime 仅日文听写，或搭配 GalTransl 7B 翻译中文（CPU 分担大部分翻译层，速度较慢）。

## 处理流程

```text
视频文件
  └─▶ FFmpeg 提取 16 kHz 单声道 WAV
        └─▶ 语义场景切分 + WhisperSeg 语音检测
              └─▶ 日语听写（Anime Whisper / Qwen3-ASR）
                    └─▶ Qwen3-ForcedAligner 逐字对齐（异常时回退 VAD）
                          └─▶ 本地翻译（GalTransl / Sakura / Sugoi，可选跳过）
                                └─▶ 译文 SRT / 双语 ASS / 日文 SRT / 复核与质检报告
```

## 显卡与显存档位

默认使用 **Anime Whisper + GalTransl 7B**，需要支持当前构建架构（标准 Windows 绿色版为 **sm_75 及以上**）的 NVIDIA GPU。

> [!WARNING]
> **GTX 16 系列兼容性提醒（Windows）**
>
> 有 GTX 1660 SUPER 用户反馈，在 v0.1.4 和 v0.1.5 中使用 Anime Whisper 时，任务显示完成，但生成的字幕为空。原因及其他受影响型号仍待确认。建议先用一段有清晰日语对白的短视频测试，再开始批量处理。[排查与反馈方法](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md#gtx-16-系列字幕为空)

| 显存档位 | 支持组合与主要策略 |
| --- | --- |
| **12 GiB 及以上** | 可选全部兼容 ASR（Anime / Qwen）与翻译模型（GalTransl / Sakura / Sugoi）；批量 24，翻译全 GPU |
| **10 GiB** | Anime + GalTransl（或仅日文）；批量 24，翻译全 GPU |
| **8 GiB** | Anime + GalTransl（或仅日文）；批量 24，缩小翻译缓冲，翻译全 GPU |
| **6 GiB** | Anime + GalTransl（或仅日文）；批量 8，翻译 18 层放 GPU，其余 CPU 分担 |
| **4 GiB（试用）** | Anime + GalTransl（或仅日文）；批量 4，FP16 对齐，翻译 6 层放 GPU，其余 CPU 分担（较慢） |

> 完整显存准入阈值与实测数据见 [Windows 使用手册 · 显存档位与批量处理](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md#显存档位与批量处理)。

## 命令行快速开始

在 Linux / WSL 或已完成[源码安装](docs/INSTALL.md)的 Windows 环境中，于仓库根目录运行：

```bash
# 默认：Anime Whisper + GalTransl 7B → 简体中文 SRT + 双语 ASS
python scripts/video_to_zh_srt.py "path/to/input.mp4"

# 仅输出日文 SRT（跳过翻译模型）
python scripts/video_to_zh_srt.py "path/to/input.mp4" --japanese-only

# 繁体中文，并额外保存一份日文 SRT
python scripts/video_to_zh_srt.py "path/to/input.mp4" --target-language zh-Hant --output-japanese

# 使用 Qwen3-ASR 或 Sakura 14B 对比
python scripts/video_to_zh_srt.py "path/to/input.mp4" --asr qwen --translator sakura

# 批量处理整个目录并开启断点续跑
python scripts/video_to_zh_srt.py "path/to/videos" --recursive --resume
```

### 默认输出文件

以输入视频 `sample.mp4` 为例，默认成品写入 `outputs/`（同时将双语 ASS 或译文 SRT 复制到视频旁），音频与中间文件写入 `work/`：

| 输出文件 | 说明 |
| --- | --- |
| `sample.zh-s.srt` / `sample.zh-t.srt` / `sample.en.srt` | 对应目标语言的译文 SRT |
| `sample.zh-s.ass` / `sample.zh-t.ass` / `sample.en.ass` | 双语 ASS（上方译文，下方日文；可选说话人性别着色） |
| `sample.ja.srt` | 日文听写 SRT（使用 `--japanese-only` 或 `--output-japanese` 时输出） |
| `work/sample/*.review.json` / `*.quality.txt` | 待复核译文与可选质检报告 |

更多参数、配置文件与单步脚本见 [docs/CLI.md](docs/CLI.md) 与 [docs/CONFIGURATION.md](docs/CONFIGURATION.md)。

## 参与贡献与文档

- 全部使用与排障文档：[docs/README.md](docs/README.md)
- 开发、测试、GUI 验收与架构说明：[docs/development/README.md](docs/development/README.md)
- 自动化检查：`ruff check scripts tests` 与 `python -m pytest -q`

## 许可证与致谢

本项目原创代码采用 **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)** 许可证发布。

第三方代码（包括改编自 [WhisperJAV](https://github.com/meizhong986/WhisperJAV) 的模块）、依赖库（PySide6、OpenCC、FFmpeg 等）及模型权重各自适用其原始条款。**请注意：项目本身的 GPL-3.0 许可证不会覆盖或取消 GalTransl、Sakura 模型的非商业用途限制。** 详情请查阅 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
