# 常见故障与排查

[文档目录](README.md) · [Windows 故障处理](WINDOWS.md#中断或失败后怎么做)

## 常见故障

### 任务完成，但 ASS 里没有对白

如果 ASS 的 `[Events]` 下没有 `Dialogue:` 行，先检查日文 SRT。GalTransl 日志中的 `Translation cache hits: 0/0` 表示翻译器读到 0 条原文。单独看到 `Translation review: 0 cues` 只说明没有待复核条目。使用 Anime Whisper 的 GTX 16 系列用户可按 [Windows 手册](WINDOWS.md#gtx-16-系列字幕为空) 检查听写结果并反馈。

### 质量检查停在 99%

先看工作目录下对应视频的 `pipeline.log`。旧版可能在复制、清理或等待进程退出时仍显示“质量检查”。仅凭百分比无法判断是否显存不足。带有[分步进度和诊断信息](WINDOWS.md#进度停在-95-到-99-时怎么看)的版本会在日志中标记当前操作。

- 最后一条是 `[quality] vad` 时，检查后续的音频分块计数。长片重新分析语音可能较慢。
- 最后一条是 `[quality] metrics` 时，检查工作盘空间，以及其他任务是否正在写入同一份 `metrics.jsonl`。
- 最后一条是 `[output] copy_` 开头的记录时，先检查视频目录权限、网络盘连接和播放器是否占用字幕。输出目录可能已有成品。
- 如果显示等待后台退出，可先查看输出文件。需要取消时使用程序内的取消按钮，保留工作目录以便续跑。

### 模型文件缺失

如果报错类似：

```text
Missing Qwen ASR model: .../models/Qwen3-ASR-1.7B
Missing Qwen forced aligner: .../models/Qwen3-ForcedAligner-0.6B
Missing GalTransl model: .../models/Sakura-GalTransl-7B-v3.7-GGUF/Sakura-Galtransl-7B-v3.7.gguf
```

按 [源码安装与模型下载](INSTALL.md#下载模型) 一节重新下载，并确认目录名和文件名没有改动。默认主线需要 anime-whisper、
WhisperSeg、Qwen forced aligner 和 GalTransl；Qwen ASR 模型只在 `--asr qwen` 时需要；
Sakura 模型只在 `--translator sakura` 时需要；Sugoi 模型只在英文目标时需要。OpenCC
是程序依赖，不是模型，源码安装随 `requirements.txt` 安装，Windows 绿色包会直接内置。
也可点模型状态旁的“管理模型…”下载或续传；程序根目录下的 `hf.cmd` 可用于手动安装。

### 翻译速度很慢

通常是 `llama-cpp-python` 没有启用 CUDA，或者 GPU 显存不足导致部分层在 CPU 上运行。先按 [CUDA 检查](#cuda-检查) 中的步骤确认。选用 6 GiB 或 4 GiB 档时，部分翻译层由 CPU 分担。4 GiB 档只把 6 层放到 GPU，翻译速度更依赖 CPU。

### 听写显示 100% 后失败

Anime 生成文字后还需对齐时间轴。打开工作目录下的 `<视频名>/pipeline.log`，从末尾向上找具体异常。单独的 `exit status 1` 不能确定原因。使用显存档位时，查找 `profile=`、`free=` 和 `required=`。若看到 `sm_` 架构不支持的提示，调低显存档位无法解决。

确认显存不足后，先关闭其他占用显存的程序，再点“继续未完成任务”。Qwen 仅支持 12 GiB 及以上档位。如需手动降低 Qwen 批量，请在 CLI 中省略 `--vram-profile`，并设置 `--qwen-batch-size`（默认 `24`）。

### `ffmpeg` 找不到

安装 FFmpeg，并确认命令在 `PATH` 中：

```bash
sudo apt install -y ffmpeg
ffmpeg -version
```

### 输出字幕串入前文

降低或关闭翻译上下文：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --context-size 0
```

### 字幕有漏识别

`--asr qwen` 默认由 WhisperSeg 决定哪些语音切片会送入 Qwen。如果整段语音岛被漏掉，先尝试调低
`--qwen-whisperseg-threshold`，或调整 `--qwen-whisperseg-max-group` /
`--qwen-whisperseg-chunk-threshold`。作为兜底，`--asr qwen --no-qwen-vad-chunks`
会均匀平铺整条时间轴，不跳过任何区域。

### 字幕有重复内容

先确认重复出现在日文听写稿还是译文。可生成质量报告查看 `suspicious_adjacent_duplicates`、`japanese_kana_left` 和 `possible_japanese_or_traditional_left`。这些字段用于定位待复核条目。若日文正常而译文与上句重复，可试着降低 `--context-size`，并检查对应的 `.review.json`。

## CUDA 检查

验证 `llama-cpp-python` 是否启用了 CUDA：

```bash
python - <<'PY'
import llama_cpp
info = llama_cpp.llama_print_system_info()
print(info.decode() if isinstance(info, bytes) else info)
PY
```

上述命令查看 llama.cpp 构建能力。处理视频时，在日志中确认 CUDA 设备和实际卸载到 GPU 的层数。Windows GUI 也可点击“刷新”检查 PyTorch、语音切分和翻译组件。
