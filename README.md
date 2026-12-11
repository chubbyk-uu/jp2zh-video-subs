# 本地视频字幕生成流水线

中文说明 | [English](README-EN.md)

这个项目用于从本地日语视频生成简体中文、繁体中文或实验性英文 SRT，并默认生成“译文在上、日文在下”的双语 ASS。也可以只生成日文 SRT，跳过翻译。下载好模型后，推理过程全部在本地完成。

Windows 用户建议直接使用
[最新绿色版](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)。
它已内置程序运行时和 FFmpeg，但不附带第三方模型权重；按 Release 里的
`INSTALL-CN.txt` 操作，可直接在 GUI 中安装模型，也可使用程序根目录下可迁移的
`hf.cmd` 手动下载。CLI 仍是完整支持的源码安装与高级用法入口。

![Windows 开发版简体中文界面，选用 8 GiB 显存档位、按阶段处理整队列，并同时保存日文 SRT](docs/images/gui-zh-cn.png)

截图来自当前 Windows 开发版，使用演示任务和 `outputs`、`work` 示例目录。绿色版可用功能以该版本的发布说明为准。操作步骤见[桌面 GUI](#桌面-gui)。

项目提供两套识别后端，用 `--asr` 选择：

- **`anime`（默认）**——用 `litagin/anime-whisper` 出文本，WhisperSeg 做弱语音切分，semantic scene 做场景边界，默认使用 Qwen forced aligner 定时，并在整段或局部对齐坍缩时自动回退 VAD 时间。它是当前 JAV/anime 风格素材的推荐主线。
- **`qwen`**——用 `Qwen3-ASR-1.7B` 出文本内容，配 `Qwen3-ForcedAligner-0.6B` 出时间轴，默认在 WhisperSeg 语音 frame 上识别，并带 aligner fallback recovery。适合作为更干净的文本/时间轴对比线。

以及三套翻译后端，由 `--target-language` 和 `--translator` 兼容选择：

- **`galtransl`（默认）**——`Sakura-GalTransl-7B-v3.7`，针对视觉小说台词做了 GRPO 强化训练的日译中模型。比 Sakura-14B 更小更快、译文更口语，原生支持 `src->dst #备注` 格式的术语表。
- **`sakura`**——`Sakura-14B-Qwen2.5-v1.0`，更大的轻小说/galgame 模型，更重，但在长难句上可作第二意见。
- **`sugoi`（实验性）**——`Sugoi-14B-Ultra`，日译英后端。默认按带编号的 10 条批量翻译，严格校验编号，并带拆分重试和逐条兜底。英文输出仍需人工复核，尤其是人名、说话方向和 ASR 已经听错的台词。

`galtransl`/`sakura` 先生成简体中文，支持内置术语表及外部术语表（`--glossary` / `--no-glossary`）；繁体中文随后使用包内 OpenCC 转换（默认通用 `s2t`，可选 `s2tw` / `s2twp` / `s2hk`）。实验性英文只使用 `sugoi`。GUI 会自动限制为兼容组合。

逐项对比与选型建议见 [docs/BACKENDS.md](docs/BACKENDS.md)。

配置文件、默认行为、常用参数、后端对比、单步运行、排障等进阶内容都在 [docs/](docs/) 下（见文末[文档 / 延伸阅读](#文档--延伸阅读)）。

## 项目功能

一键流程会执行以下步骤：

1. 用 `ffmpeg` 从视频抽取 16 kHz 单声道 WAV 音频。
2. 用所选识别后端（默认 `anime`）识别日语并生成日语 SRT。
3. 翻译为所选目标语言（默认 `zh-Hans`）；`zh-Hant` 会追加 OpenCC 转换（默认 `s2t`，可通过 `--opencc-config` 选择 `s2tw` / `s2twp` / `s2hk`）。
4. 默认生成双语 ASS（译文在上、日文在下），并复制到输入视频同目录。
5. 调参/测试时可加 `--quality-report` 输出按目标语言检查的质量报告。

只需日文字幕时，加 `--japanese-only`。需要翻译且想保留一份日文 SRT 时，加 `--output-japanese`。

默认的 anime 后端采用 WJ-style 识别框架（semantic scene + WhisperSeg 短语音 frame + `litagin/anime-whisper` 文本 + forced alignment，并在局部/整段坍缩时回退 VAD）。`--asr qwen` 可用于对比听写文本和时轴。流水线先释放识别模型，再加载翻译模型。生成的 SRT 会排序并消除时间重叠。[识别后端说明](docs/BACKENDS.md)

CLI 直接处理视频目录时，按文件大小从小到大处理，并在后台单路预提取下一部视频的音频。桌面 GUI 按队列顺序处理，可选择逐个视频完成或按阶段处理整队列。

项目不依赖在线 API。模型文件不包含在仓库里，也不建议提交到 Git。

## 目录结构

```text
.
├── models/                         # 本地模型目录，不提交
│   ├── anime-whisper/               # 默认 anime ASR 文本模型
│   ├── whisperseg/model.onnx        # 默认 anime 弱语音 VAD 模型
│   ├── Qwen3-ASR-1.7B/              # 可选 Qwen ASR 模型（文本内容）
│   ├── Qwen3-ForcedAligner-0.6B/    # 默认 Anime/Qwen 定时模型
│   ├── Sakura-GalTransl-7B-v3.7-GGUF/ # 默认翻译模型
│   ├── Sakura-14B-Qwen2.5-v1.0-GGUF/ # 备选（更大）翻译模型
│   ├── Sugoi-14B-Ultra-GGUF/           # 可选日译英模型
│   └── voice-gender-classifier/     # 可选 ECAPA 性别模型（双语上色用）
├── outputs/                         # 最终译文字幕输出
├── scripts/
│   ├── video_to_zh_srt.py           # 一键视频到中文字幕
│   ├── transcribe_ja_srt_qwen.py    # 音频到日语 SRT（Qwen/anime 共用后端）
│   ├── quality_report.py            # 字幕质量报告
│   ├── translate_srt_galtransl.py   # 日语 SRT 到中文字幕（默认 Sakura-GalTransl）
│   ├── translate_srt_sakura.py      # 日语 SRT 到中文字幕（Sakura-14B）
│   ├── translate_srt_sugoi.py       # 日语 SRT 到英文字幕（Sugoi）
│   ├── convert_srt_opencc.py        # 简体到繁体 SRT 转换
│   ├── download_models.py            # GUI/CLI 模型下载队列
│   ├── model_catalog.py              # 统一的模型路径与文件要求
│   ├── retime_existing_subtitles.py # 基于已有产物批量重定时并刷新 ASS
│   ├── make_bilingual_ass.py        # 双语 ASS（中文在上，日文在下）+ 说话人性别上色
│   ├── ecapa_gender.py              # vendoring 的 ECAPA-TDNN 声纹性别分类器
│   └── srt_utils.py                 # 共享的 SRT 解析、时间和区间工具
├── docs/                            # 详细文档（后端对比、使用详解）
├── tests/                           # 纯函数与批处理流水线的 pytest 单元测试
└── work/                            # 中间文件（音频、各阶段 SRT）
```

## 运行环境

已验证环境：

- OS：Ubuntu 24.04 / Linux x86_64
- Python：3.11 或 3.12（当前测试主机使用 Python 3.12）
- FFmpeg：6.1.1
- `qwen-asr`：0.0.6（Qwen 识别与 forced-aligner 运行时；会带入 `torch`、`transformers`、`librosa`、`soundfile`）
- `onnxruntime-gpu`：1.27.0（默认 anime 后端的 WhisperSeg VAD；由脚本直接导入，不随 `qwen-asr` 带入——CPU-only 主机改装 `onnxruntime`）
- `torch`：2.12，已在 RTX 50 系（Blackwell）显卡上验证
- `llama-cpp-python`：0.3.33（翻译使用 GPU 时需安装 CUDA 构建）
- `numpy`：2.4.6（semantic scene 所用的 `numba` 要求 `<2.5`）
- `huggingface-hub`：0.36.2
- `opencc`：1.4.1（Windows 绿色包运行时内置）

推荐硬件：

- GPU：建议使用 12 GiB 或以上的 NVIDIA GPU，可选择所有兼容模型。10、8、6 GiB 档位支持默认 Anime + GalTransl，以及仅用 Anime 生成日文 SRT。8 GiB 档缩小翻译缓冲，6 GiB 档降低 ASR 批量并让 CPU 分担部分翻译推理。启动和加载模型前都会检查剩余显存。[档位及显存要求](docs/USAGE.md#桌面-gui)
- CPU：建议 8 核以上。
- 内存：建议 16 GB 以上，32 GB 更稳。
- 磁盘：至少预留 20 GB，用于模型和生成文件。

默认 anime 后端和 Qwen 对比线都需要 CUDA GPU。

> GPU/驱动提示：`qwen-asr` 基于 PyTorch，安装的 `torch` 必须匹配显卡。在很新的显卡上（如 NVIDIA Blackwell / RTX 50 系），PyPI 默认 wheel 可能没有对应算力的核函数——先装匹配的 CUDA 版本，例如 `pip install --index-url https://download.pytorch.org/whl/cu128 torch torchaudio`。

## 安装依赖

创建并激活 Python 3.11 或 3.12 虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -r requirements.txt
```

安装 FFmpeg：

```bash
sudo apt update
sudo apt install -y ffmpeg
```

`llama-cpp-python` 从 PyPI 安装时通常是 CPU 版。如果希望翻译阶段使用 GPU，需要在安装 CUDA Toolkit 和编译工具链后重新编译安装：

```bash
CMAKE_ARGS='-DGGML_CUDA=on' FORCE_CMAKE=1 \
  python -m pip install --force-reinstall --no-cache-dir llama-cpp-python==0.3.33
```

## 下载模型

GUI 在模型状态旁提供“管理模型…”窗口。它可以勾选当前 ASR/翻译配置所需
模型或全部缺失模型，并按界面顺序逐个从 Hugging Face 官方站或第三方 HF-Mirror 下载；
下载优先使用 Hugging Face/Xet 客户端，取消时保留未完整文件供下次续传；窗口内可选填
不需要认证的 HTTP/HTTPS 代理，也可以取消“优先使用 Hugging Face/Xet”而直接使用支持
断点续传的兼容 HTTP。模型管理器还可以打开或清空共享 Xet 下载缓存，不会删除已安装模型。
HF-Mirror 只用于公开模型，下载器不会把本机缓存的 Hugging Face 私有令牌转发给第三方
镜像。已安装模型可以重新下载，也可以经二次确认后删除。
下载后端选项属于 GUI 和本项目的 `scripts/download_models.py` 辅助程序，不是根目录
Hugging Face `hf.cmd` 支持的参数；项目下载 CLI 示例见
[docs/USAGE.md](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/USAGE.md)。

程序根目录的 `hf.cmd` 仍可用于手动安装，源码安装也可以继续使用下面的命令。手工命令
固定到当前模型目录使用的同一组上游 revision，避免仓库默认分支后续变化导致下载内容
静默改变。

一键默认流程需要的模型：

- Anime ASR 文本：[`litagin/anime-whisper`](https://huggingface.co/litagin/anime-whisper)
- Anime 弱语音 VAD：[`TransWithAI/Whisper-Vad-EncDec-ASMR-onnx`](https://huggingface.co/TransWithAI/Whisper-Vad-EncDec-ASMR-onnx)
- Anime/Qwen 定时：[`Qwen/Qwen3-ForcedAligner-0.6B`](https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B)
- 翻译模型：[`SakuraLLM/Sakura-GalTransl-7B-v3.7`](https://huggingface.co/SakuraLLM/Sakura-GalTransl-7B-v3.7)

可选对比模型：

- Qwen 对比线：[`Qwen/Qwen3-ASR-1.7B`](https://huggingface.co/Qwen/Qwen3-ASR-1.7B)
- 实验性英文翻译：[`sugoitoolkit/Sugoi-14B-Ultra-GGUF`](https://huggingface.co/sugoitoolkit/Sugoi-14B-Ultra-GGUF)

`hf` 命令由 `requirements.txt` 里的 `huggingface-hub` 提供。下载到脚本默认目录：

```bash
mkdir -p models

# 默认 anime 识别后端
hf download litagin/anime-whisper \
  --revision 22e2008a8182b357da3922a6308d095008f72973 \
  --local-dir models/anime-whisper

mkdir -p models/whisperseg
hf download TransWithAI/Whisper-Vad-EncDec-ASMR-onnx \
  model.onnx \
  --revision 6ac29e2cbf2f4f8e9b639861766a8639dd666e9c \
  --local-dir models/whisperseg

# 默认 Anime 定时与 Qwen 定时
hf download Qwen/Qwen3-ForcedAligner-0.6B \
  --revision c7cbfc2048c462b0d63a45797104fc9db3ad62b7 \
  --local-dir models/Qwen3-ForcedAligner-0.6B

# 可选 Qwen 识别对比线
hf download Qwen/Qwen3-ASR-1.7B \
  --revision 7278e1e70fe206f11671096ffdd38061171dd6e5 \
  --local-dir models/Qwen3-ASR-1.7B

# 默认翻译模型（Sakura-GalTransl-7B-v3.7，约 6.25GB 高质量量化档）
hf download SakuraLLM/Sakura-GalTransl-7B-v3.7 \
  Sakura-Galtransl-7B-v3.7.gguf \
  --revision 759d76b1745f4428308de6564c5ab710d4358b2e \
  --local-dir models/Sakura-GalTransl-7B-v3.7-GGUF
```

默认流程至少应包含：

```text
models/anime-whisper/config.json
models/anime-whisper/model.safetensors
models/anime-whisper/preprocessor_config.json
models/anime-whisper/tokenizer_config.json
models/anime-whisper/merges.txt
models/anime-whisper/vocab.json
models/whisperseg/model.onnx
models/Qwen3-ForcedAligner-0.6B/config.json
models/Qwen3-ForcedAligner-0.6B/model.safetensors
models/Qwen3-ForcedAligner-0.6B/preprocessor_config.json
models/Qwen3-ForcedAligner-0.6B/tokenizer_config.json
models/Qwen3-ForcedAligner-0.6B/merges.txt
models/Qwen3-ForcedAligner-0.6B/vocab.json
models/Sakura-GalTransl-7B-v3.7-GGUF/Sakura-Galtransl-7B-v3.7.gguf
```

Qwen 对比线还需要：

```text
models/Qwen3-ASR-1.7B/config.json
models/Qwen3-ASR-1.7B/model-00001-of-00002.safetensors
models/Qwen3-ASR-1.7B/model-00002-of-00002.safetensors
models/Qwen3-ASR-1.7B/model.safetensors.index.json
models/Qwen3-ASR-1.7B/preprocessor_config.json
models/Qwen3-ASR-1.7B/tokenizer_config.json
models/Qwen3-ASR-1.7B/merges.txt
models/Qwen3-ASR-1.7B/vocab.json
```

更大的 `sakura` 翻译（`--translator sakura`）改用
[`SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF`](https://huggingface.co/SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF)：

```bash
hf download SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF \
  sakura-14b-qwen2.5-v1.0-iq4xs.gguf \
  --revision f370f85114971e556ba9ab7cdfd00fe9fe88dd53 \
  --local-dir models/Sakura-14B-Qwen2.5-v1.0-GGUF
```

实验性英文输出（`--target-language en`）需要 Sugoi 14B Ultra：

```bash
hf download sugoitoolkit/Sugoi-14B-Ultra-GGUF \
  Sugoi-14B-Ultra-Q4_K_M.gguf \
  --revision d8dd836bf519a604530779cbf5ce13ffb35c3eeb \
  --local-dir models/Sugoi-14B-Ultra-GGUF
```

双语字幕的说话人性别上色（加 `--colour-by-speaker` 开启）需要 ECAPA 声纹性别模型
[`JaesungHuh/voice-gender-classifier`](https://huggingface.co/JaesungHuh/voice-gender-classifier)（约 60 MB，仅依赖 torch）。它是可选的——不下载也能正常输出双语 ASS，只是不上色：

```bash
hf download JaesungHuh/voice-gender-classifier \
  --revision db1222153bd60337e900be22add7af180452adc0 \
  --local-dir models/voice-gender-classifier
```

```text
models/voice-gender-classifier/model.safetensors
models/voice-gender-classifier/config.json
```

## 一条命令生成中文字幕

处理单个视频：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4
```

这条命令就是默认主线：`anime` 识别（anime-whisper + WhisperSeg + semantic scene +
forced alignment + VAD fallback 定时）、`galtransl` 翻译、生成中文 SRT 和双语 ASS。调参/测试时加
`--quality-report` 才生成质量报告。常用变体：

```bash
# 默认识别 + 默认翻译（Anime + GalTransl）
python scripts/video_to_zh_srt.py path/to/input.mp4

# 默认 anime 识别，但关闭 semantic scene 做 A/B 对比
python scripts/video_to_zh_srt.py path/to/input.mp4 --anime-scene-backend none

# Qwen 对比线
python scripts/video_to_zh_srt.py path/to/input.mp4 --asr qwen

# 保持默认 anime 识别，只切换翻译模型
python scripts/video_to_zh_srt.py path/to/input.mp4 --translator sakura

# 繁体中文（默认通用 OpenCC s2t；可用 --opencc-config 指定 s2tw / s2twp / s2hk）
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant --opencc-config s2twp

# 外部术语表（支持 src->dst #备注、TSV 或 JSON；默认叠加覆盖内置术语，加 --no-glossary 则仅用外部表）
python scripts/video_to_zh_srt.py path/to/input.mp4 --glossary path/to/terms.txt

# 实验性英文（兼容后端为 Sugoi，建议人工复核）
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language en --translator sugoi
```

批量处理目录下的常见视频文件：

```bash
python scripts/video_to_zh_srt.py path/to/videos/
```

递归处理子目录：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --recursive
```

批量的处理顺序（小文件优先）和音频后台预抽取见开头的[项目功能](#项目功能)，无需额外参数。

如果在 WSL 里处理 Windows 盘里的视频，请使用泛化后的 Linux 挂载路径：

```bash
python scripts/video_to_zh_srt.py "/mnt/<drive>/<path-to-videos>"
```

公开文档、Issue 或日志里不要写入真实本机路径。

更多用法（配置文件、完整默认行为、所有常用参数、单步运行、CUDA 验证、排障）见 [docs/USAGE.md](docs/USAGE.md)。

## 桌面 GUI

### Windows 绿色版

1. 从[最新绿色版](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)下载全部 `jp2zh-video-subs-windows-x64-cuda-program.7z.*` 分卷。
2. 把所有分卷放在同一目录，用 7-Zip 或 NanaZip 从 `.7z.001` 开始解压。
3. 双击解压目录里的 `jp2zh-subtitle-tool.exe`。
4. 先选识别模型和字幕语言，再在“管理模型…”中点击“选择当前配置所需模型”，选好下载来源，点“下载所选”。用 `hf.cmd` 手动安装的步骤见 Release 附带的 `INSTALL-CN.txt`。

升级时，把程序解压到新目录，再将旧版的 `models` 目录复制过去。旧目录里需要保留的输出和工作文件可单独备份。
程序包内置 Python、FFmpeg 和 CUDA 运行库，需要可用的 NVIDIA 驱动。首次启动会列出缺少的模型。手动更改模型文件后，可点击“刷新”重新检测设备。

### 任务队列与报告

- 拖入视频或文件夹，选择识别模型和字幕语言，再点击“开始处理”。选“仅日文 SRT”会跳过翻译，模型管理器也只选识别所需模型。要在译文或双语 ASS 之外另存日文，勾选“同时保存日文 SRT”。
- “逐个视频完成”是默认方式，优先拿到第一部成品。“按阶段处理整队列”先抽取全部音频，再依次完成听写和翻译，复用各阶段的模型。音频默认 1 路提取，可在按阶段模式中选择 2 路。显存不足暂停后，释放显存或调整档位，再点“继续未完成任务”。程序会校验并复用已完成阶段。[处理顺序与恢复说明](docs/STAGED_QUEUE_PLAN.md)
- 重启后会恢复未完成的任务。源视频所在的磁盘暂时离线时，任务仍留在列表中，其余可用任务可以继续。恢复磁盘连接后再次点击“开始处理”。失败或取消的任务可先点“重试失败项”。
- 完成任务后，双击任务行，或右键选择“查看复核 / 术语报告…”，即可打开可用报告。带复核提示的任务会显示需要检查的字幕条数。
- 可在“高级字幕与翻译设置…”中选择繁体 OpenCC 方案或加载外部术语表。

v0.1.3 通过了 Windows 原生启动检查，并在 RTX 5080 上跑通 Anime + GalTransl 和 Qwen + GalTransl 两条流程。更早的验收记录见 [GUI 测试计划](docs/GUI_TEST_PLAN.md)。

### 从源码启动 GUI

同一套 PySide6 GUI 也可以从源码运行：

```bash
python -m pip install -r requirements-gui.txt
python scripts/run_gui.py
```

GUI 复用现有 CLI 流水线，不维护另一套推理逻辑。`packaging/windows/` 保留了固定版本的运行时输入和可复现的 Windows 组装脚本。

## 输出文件

以 `path/to/input.mp4` 为例，默认输出：

- `work/input/input.wav`：抽取出来的 16 kHz 单声道音频。
- `work/input/input.ja.srt`：主识别日语字幕，默认也是翻译输入。
- `work/input/pipeline.log`：完整流水线日志，记录每个子进程的时间戳、stdout 和 stderr。追加模式，终端断连或系统重启也不会丢。
- `work/input/input.quality.txt`：质量报告，仅在加 `--quality-report` 时生成。
- `work/metrics.jsonl`：仅在加 `--quality-report` 时，每处理一个视频追加一行 JSON 关键质量指标（条数、VAD 覆盖率、假名残留、相邻重复）。跨视频跨运行共用一个文件，方便对比调参前后的变化。
- `outputs/input.zh-s.srt`：最终简体中文字幕；繁体和英文分别使用 `.zh-t.srt`、`.en.srt`。
- `.review.json` 记录需要人工检查的字幕和对应原文。GalTransl 或 Sakura 启用术语表时，还会生成 `.terms.txt` 术语报告。
- `path/to/input.zh-s.ass`：拷贝到输入视频同目录的双语 ASS；另外两种目标使用对应的 `.zh-t.ass`、`.en.ass`。双语输出默认开启，所以放到视频同目录的是 ASS 而**不是** SRT。加 `--no-bilingual` 时改为复制译文 SRT。

日语 SRT 保持识别到的真实语音时间，用于 VAD 覆盖率和质量报告。
译文 SRT 是最终显示字幕：一键流程会轻微延长每条字幕的结束时间，
避免短句在语音结束瞬间立刻消失。双语 ASS 的时间轴来自译文 SRT；
ASS 里的日文只按字幕序号对齐贡献文本。
默认当一条中文字幕超过 20 个可见字符（标点也计数）时，会在最接近中点的
`。？！.!?，、,` 后分为两行显示，紧跟的闭引号留在上行。两行仍是一条 SRT/ASS cue，时间轴不变。没有可用标点时保持原行。
用 `--display-wrap-max-chars 0` 可关闭，或传入其他阈值调整。
英文默认以 60 个字符作为单行换行触发值，只在单词边界换行，并保持最多两行。此前基于两份、
合计 200 条英文评测字幕，较保守的 42 档已确认处于 1280×720 ASS 安全宽度内；60 的新默认值
用于减少过早换行。由于英文翻译仍是实验性功能，建议同时人工检查译文质量，以及目标播放器和
分辨率下的最终渲染效果。

## 文档 / 延伸阅读

- [docs/BACKENDS.md](docs/BACKENDS.md) — 识别后端及中英翻译后端逐项对比、工作方式、选型建议。
- [docs/USAGE.md](docs/USAGE.md) — 配置文件、完整默认行为、所有常用参数、单步运行、CUDA 验证、常见问题排障。
- [docs/GUI_TEST_PLAN.md](docs/GUI_TEST_PLAN.md) — GUI 可执行测试矩阵、Windows 绿色版验收用例，以及运行/缺陷记录模板。
- [docs/STAGED_QUEUE_PLAN.md](docs/STAGED_QUEUE_PLAN.md) — 按阶段处理队列的实施计划与进度，含模型复用、并行抽取和故障恢复。
- [docs/MODEL_EVALUATION_PLAN.md](docs/MODEL_EVALUATION_PLAN.md) — 已结束的质量评估与模型对照计划；保留实施范围，Windows 未验证。
- [docs/MODEL_EVALUATION_PROGRESS_20260928.md](docs/MODEL_EVALUATION_PROGRESS_20260928.md) — 首轮 10 段试样实施结果、候选模型对照及结论边界；不作为全片准确率排名。
- [docs/MODEL_EVALUATION_EXPANSION_20260928.md](docs/MODEL_EVALUATION_EXPANSION_20260928.md) — 困难对白扩展首批：锁定分组、选样证据、弃用原因与测试限制。
- [docs/MODEL_EVALUATION_DECISION_20260928.md](docs/MODEL_EVALUATION_DECISION_20260928.md) — 20 段对照与两轮观看盲测收尾：三款候选均不接入、默认不变；实验数据已删除，进一步选型暂停。

## 测试

纯函数部分（SRT 解析、时间换算、区间计算、噪声/重复判定、翻译清洗）有 `pytest` 单元测试覆盖，不需要模型或 GPU：

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
ruff check scripts tests
```

pytest 与 Ruff 的公共配置位于 `pyproject.toml`，`.editorconfig` 统一 UTF-8、LF
行尾、缩进和文件末尾换行。开始测试前先安装 `requirements.txt`；修改桌面 GUI
时改为安装 `requirements-gui.txt`。GitHub Actions 在推送到 `main` 或向 `main` 提交 PR 时运行
CPU 测试、Ruff、Shell 语法检查和 Qt 翻译目录校验。CUDA 推理和 Windows 绿色包在发布前单独验收。详见 [CI 工作流](.github/workflows/ci.yml)。

## Git 提交建议

建议提交：

- `README.md`、`README-EN.md`、`LICENSE`、`docs/` 下已跟踪的公开文档，以及依赖和开发配置文件
- `scripts/`
- `tests/`
- `.gitignore` 与目录占位文件

不要提交：

- `models/`
- 私有输入视频
- `work/`
- 生成的 `outputs/`
- 本地项目计划 `docs/PLAN.md`
- 虚拟环境和 `__pycache__/`

## 许可证

本仓库原创代码采用 [MIT License](LICENSE)。第三方代码、依赖库、FFmpeg
构建和模型权重继续适用各自的许可证，详见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。其中，MIT 许可证不会覆盖或
取消 GalTransl、Sakura 翻译模型的非商业使用限制。

## 后续改进

- 继续对比默认 anime 主线和当前 Qwen 对比线，重点看弱语音召回、局部误听和可读性切分。
- 继续优化 Qwen 文本准确率；除非人工复核证明幻觉和尾部漂移不会回退，否则不把长 merge 上下文重新设为默认。
- Qwen 空窗补捞 / recapture 已移除；后续继续通过 WhisperSeg/scene framing 和文本识别质量来提升 Qwen 召回，而不是再跑二次 ASR。
- HY-MT 翻译后端和旧版 Whisper ASR 后端已移除；现在流水线提供两套 ASR 后端（`anime`/`qwen`）和三套翻译后端（`galtransl`/`sakura`/`sugoi`），并校验目标语言兼容性。
- 继续改进 ASR 后处理，减少孤立符号、无意义短字幕、乱码和片尾噪声词。
