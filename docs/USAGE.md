# 使用详解：配置、默认行为、常用参数、单步运行与排障

> 详细文档，仅提供中文。项目总览与上手见 [README.md](../README.md)（中文）/ [README-EN.md](../README-EN.md)（English）。后端逐项对比见 [BACKENDS.md](BACKENDS.md)。

## 配置文件

一键命令的用法不变：输入视频或目录仍然写在命令行里。TOML 配置文件是可选功能，主要用来保存一套可复用的调参组合，避免每次输入很长的命令。

打印当前完整生效配置，作为可复用的扁平 TOML 模板：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --print-config > pipeline.toml
```

修改需要固定的值后，用配置文件运行：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --config pipeline.toml
```

配置 key 使用 argparse 的目标名，也就是下划线形式。例如：

```toml
asr = "qwen"
translator = "galtransl"
qwen_batch_size = 16
lead_out_seconds = 0.8
min_display_seconds = 1.5
```

TOML 必须是扁平结构；`[asr]`、`[translation]` 这类 section 会被拒绝。`input`/`output` 属于每次运行的 IO 参数，不会出现在 `--print-config` 的输出里，输入路径始终在命令行传入。命令行传入的普通取值参数会覆盖 TOML。`quality_report = true`、`resume = true` 这类单向开关一旦在 TOML 里设为 `true`，同一条命令无法用 `--no-*` 关掉；需要修改 TOML，或为不同模式准备不同配置文件。

## 默认行为

一键流程默认使用：

- 识别后端：`anime`（`models/anime-whisper` + `models/whisperseg/model.onnx` + `models/Qwen3-ForcedAligner-0.6B`）
- Anime semantic scene 预切分：开启（`--anime-scene-backend semantic`；用 `--anime-scene-backend none` 关闭）
- Anime 定时模式：`aligner_fallback`。forced aligner 正常时使用逐字时间；整段或局部 source unit 对齐坍缩时自动回退 VAD。`--anime-timestamp-mode vad_only` 保留用于 A/B，`aligner_only` 仅用于诊断。
- Anime WhisperSeg frame 默认值：`max_group=5.0`、`chunk_threshold=0.5`、`max_speech=5.0`、`min_frame=0.1`、`threshold=0.35`
- Anime semantic scene ASR pad：`--anime-scene-asr-pad-seconds 0.35`，匹配 WhisperJAV 的 padded `asr_processing` scene window；相邻场景的 WhisperSeg 结果会先归并为 canonical frame，避免重叠区重复识别。
- Anime 不使用 Qwen 的 WhisperSeg context `merge` 路径；该参数组只属于 Qwen。
- Anime cleaner：开启，清理省略号-only 片段、句首软省略号和短重复伪迹。forced-align 输出以 anime 原始文本单元为权威，不用纯时间间隙随意切句，再由共享最终清理删除重叠和闪字幕。
- Qwen 对比线：用 `--asr qwen` 开启。默认使用 WhisperSeg frame（`--qwen-vad-backend whisperseg`），Qwen 参数为 `max_group=6.0`、`chunk_threshold=1.0`、`max_speech=5.0`、`min_frame=0.1`、`threshold=0.35`；用 `--asr qwen --no-qwen-vad-chunks` 做固定 30 秒平铺。
- Qwen context 模式：默认 `--qwen-whisperseg-context-mode none`；`merge` 仍可实验，但当前测试里更长的 merge 窗口会增加幻觉，不作为默认。`pad` 模式已移除，因为它是额外 per-frame context expansion，实测容易污染识别。`--qwen-scene-asr-pad-seconds 0.35` 只控制 semantic scene 的 WhisperSeg processing window；无论 `none` 还是 `merge`，最终 Qwen job 都按 owned WhisperSeg frame 的精确首尾切音频。
- Qwen 定时、分句与生成：默认 `--qwen-timestamp-mode aligner_fallback`、`--qwen-scene-backend semantic`、`--qwen-scene-asr-pad-seconds 0.35`、`--qwen-phrase-max-chars 80`、`--qwen-phrase-max-internal-gap 1.5`、`--qwen-max-new-tokens 4096`、`--qwen-repetition-penalty 1.1`、`--qwen-max-tokens-per-second 20.0`。step-down retry 已在共享子脚本实现，但不是顶层默认路径。
- Qwen `vad_only` 定时只作为诊断模式使用。显式设置 `--qwen-timestamp-mode vad_only` 时，必须同时设置 `--qwen-whisperseg-context-mode none`；纯 VAD 定时无法过滤从 merge 上下文里听到的邻近文本，所以管线会拒绝这种组合。
- 对 Qwen 输出的 Whisper 式幻觉过滤：关闭（用 `--asr qwen --qwen-filter-hallucinations` 开启）
- 纯语气词过滤：共享 qwen/anime 子脚本默认开启。整条归一化后只剩一个单语气词（うん/ん/ねえ/あ 等）、不含台词的 cue 会被丢弃——默认 anime 线是两侧各有 `--anime-isolated-interjection-silence 3.0` 秒静默的孤立单条，或连续 3 条及以上的语气词链。只有**整条等于单语气词**的 cue 才会被删，所以任何含实词的台词都会保留。anime 用 `--anime-isolated-interjection-silence 0` 关闭，qwen 用 `--qwen-isolated-interjection-silence 0` 关闭（同时关掉成链规则）。
- 语气词重复拼接折叠：共享 qwen/anime 子脚本默认开启，但只折叠至少 3 次、且每次都由明确标点分隔的失控 filler loop。无标点重复和正常双重复（如「ふふっ」「ねえねえ」「あ、ああ」）保留。anime 可用 `--no-anime-collapse-filler-repetition` 做 A/B，qwen 用 `--no-qwen-collapse-filler-repetition`。
- 通用失控重复折叠：共享 qwen/anime 子脚本默认开启。类似「行く」连续重复很多次的短语 flood 会在最终字幕前折成两个，普通 2-3 次强调会保留。
- 翻译后端：`galtransl`（`models/Sakura-GalTransl-7B-v3.7-GGUF/Sakura-Galtransl-7B-v3.7.gguf`）；用 `--translator sakura` 切 Sakura-14B
- 字幕目标：默认简体中文 `zh-Hans`；`zh-Hant` 在中文翻译后使用 OpenCC 通用 `s2t`；实验性 `en` 使用 `sugoi`
- 识别语言：日语 `ja`
- 翻译上下文：GalTransl/Sakura 默认前 6 轮；设为 0 则逐句独立翻译。Sugoi 不支持该参数，GUI 会禁用它，CLI 显式传入会在启动时拒绝。
- 批量翻译：GalTransl 默认 8 条，Sugoi 默认 10 条；`0` 和 `1` 都表示逐条翻译；Sakura 不使用该参数。GalTransl 依赖逐行契约并拆分重试；Sugoi 使用严格编号校验、拆分重试和逐条兜底。两者都不会因批量结构错误而丢失输出槽位。
- 显示换行：中文默认 20 个可见字符后寻找附近标点；英文总长度超过 60 个字符时，在单词边界分成最多两行，无法在两行内满足时会写入日志提示。`0` 关闭。
- 中文字幕显示时间：默认尾延 0.5 秒，并保证最短显示 1.5 秒
- 质量报告：生产字幕默认关闭；调参/测试时用 `--quality-report` 开启
- 抽取音频：默认保留 WAV，方便复查和调参

使用 `--asr qwen` 时，Qwen 跑 WhisperSeg-framed 主识别。用
`--qwen-whisperseg-threshold`、`--qwen-whisperseg-max-group`、`--qwen-whisperseg-chunk-threshold`
在召回和切片数之间权衡。需要不依赖语音簇的兜底对比时，用 `--asr qwen --no-qwen-vad-chunks`。

Qwen context `merge` 模式可以让 Qwen 听到多个相邻 WhisperSeg frame，同时保留当前时间轴保护；但当前默认是
`--qwen-whisperseg-context-mode none`。需要调相邻 frame 合并时，用
`--qwen-whisperseg-context-mode merge` 配合
`--qwen-whisperseg-context-target-seconds` / `--qwen-whisperseg-context-merge-gap`。
`target-seconds` 是软目标：未达目标时按 `merge-gap` 桥接间隔，一旦合并窗口超过软目标，容忍度收紧到 `--qwen-whisperseg-context-after-target-gap`（0.2 秒），从而在下一个真实停顿处收尾，而不是等撞到硬上限时被句中硬切；真正的安全上限由
`--qwen-whisperseg-context-hard-max-seconds`（15 秒）控制，只约束真正无停顿的连续语音。`merge`
只把多个相邻 WhisperSeg frame 合并为一个识别窗口；不会向该窗口两端额外加 `--qwen-scene-asr-pad-seconds`。该参数仅用于 WhisperSeg 的 scene processing window。
旧的 `--qwen-whisperseg-context-pre/post-seconds` 和 pad ratio 参数已经从 CLI 删除；旧命令或 TOML 配置需要移除这些参数。

不要把 Qwen `vad_only` 定时和 `merge` 上下文一起开。这个诊断模式没有
aligner ownership filter，Qwen 从邻近上下文里听到的文本可能再次落到当前 VAD
区域里，形成整句重复。只在需要隔离“文本识别质量”和“forced aligner 行为”时使用
`--asr qwen --qwen-timestamp-mode vad_only --qwen-whisperseg-context-mode none`；正式跑
Qwen 字幕时保持默认的 `aligner_fallback + context none` 路径，除非正在显式测试
`merge`。

## 常用参数

### 路径与批处理

指定单个视频的输出路径：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --output outputs/input.zh-s.srt
```

显式 `--output` 必须使用 `.srt` 扩展名。流水线会在启动任何子进程前检查输入视频、
最终 SRT/ASS、工作目录中间产物、术语报告、清单和临时文件，以及事件日志、取消文件和
启用的 metrics 日志路径；存在覆盖输入或产物互撞风险时会直接拒绝运行。
GUI 会在启动前检查整个队列，不同目录的同名视频也不能共用输出或工作路径；遇到此提示时，
可先给视频改成不同名称，或分批处理并分别指定输出及工作目录。Windows 下路径比较不区分大小写。
不同 CLI／GUI 进程如果占用同一工作或输出路径，后启动的流水线会报出路径已被占用，
在写入事件日志或执行阶段前退出。文件锁由操作系统在退出时释放，字幕写入使用独立临时文件；
锁目录位于用户的 `~/.cache/jp2zh-video-subs/locks/`，源码和绿色版共用，不依赖各自的 TEMP。

批量处理时指定输出目录：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --output-dir outputs
```

批量处理时，如果某个视频失败后继续处理后面的视频：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --continue-on-error
```

不把最终字幕拷贝到输入视频同目录：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --no-copy-to-video-dir
```

### 后端选择

选择识别后端（默认 `anime`），改用 Qwen：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --asr qwen
```

选择翻译后端（默认 `galtransl`），改用 Sakura-14B：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --translator sakura
```

输出繁体中文或实验性英文（英文建议人工复核）：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language en --translator sugoi
```

自动命名分别使用 `.zh-s.srt/.ass`、`.zh-t.srt/.ass`、`.en.srt/.ass`。
显式 `--output` 时文件名仍由调用者决定。

### 召回与对比

Qwen 后端用固定均匀平铺代替 WhisperSeg/VAD 切片（适合作为 framing 兜底对比，通常漂移更大）：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --asr qwen --no-qwen-vad-chunks
```

需要调召回时，优先调 WhisperSeg frame 参数，或用 `--asr qwen --no-qwen-vad-chunks`
做固定平铺对比。

### 质量报告、音频和续跑

为调参/测试生成质量报告：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --quality-report
```

质量报告的音频覆盖率检查可以使用 ASR metadata 或 WhisperSeg。一键 anime 路径默认让质量报告使用 WhisperSeg，以匹配 anime 的切分方式；其他路径使用 `auto`。可以用 `--quality-vad-backend metadata`、`whisperseg` 或 `auto` 显式指定。生产字幕通常不需要质量报告。`--skip-quality-report` 仅保留兼容性，因为未指定 `--quality-report` 时本来就不会生成报告。

处理完成后删除抽取出来的 WAV：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --delete-audio
```

也可以使用 GUI 共用的显式清理策略。清理只在任务成功后执行；失败或取消时保留全部可续跑
产物。`final_only` 只删除已知的 WAV、日语 SRT 和对应 ASR metadata，不会直接删除工作目录，
质量报告和 `pipeline.log` 会保留：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --cleanup-policy keep_all
python scripts/video_to_zh_srt.py path/to/input.mp4 --cleanup-policy delete_audio
python scripts/video_to_zh_srt.py path/to/input.mp4 --cleanup-policy final_only
```

旧的 `--delete-audio` 等价于 `--cleanup-policy delete_audio`；不要同时传入冲突策略。

复用已抽取的 WAV、跳过重新 `ffmpeg`（在同一视频上反复跑流程调 ASR/翻译时很方便）：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --reuse-existing-audio
```

从中断处续跑时，`--resume` 只跳过清单验证通过的阶段。音频清单绑定输入视频身份、
抽取参数和 WAV 哈希；ASR 清单绑定 WAV、识别后端、完整有效参数、识别／对齐及实际使用的
WhisperSeg 模型身份、日语 SRT
及 metadata 哈希；翻译清单绑定日语 SRT 内容、目标语言、翻译后端、模型、prompt schema、
上下文/批量/换行设置和最终 SRT 哈希。旧工作目录里没有新版清单的产物会自动重跑一次，
之后才可安全复用。ASR 与翻译 SRT、metadata 和清单均通过临时文件原子替换，失败或取消
不会用半成品覆盖已有最终文件。

翻译的空译文、假名残留和重复／失控检查属于启发式质量提示，重试后仍有风险时不会因为
个别字幕中止整片。GalTransl／Sakura 对限定范围的短发声作保守拟音；专名等残留假名可保留并
提示复核；无法恢复的普通对白空译／失控输出显示 `【翻译待复核】`。实验性 Sugoi 英文对应
显示 `[Translation needs review]`。字幕编号及时间轴保留，后续字幕继续处理。

SRT 旁的 `.review.json` 保存复核数量、编号、时间、日文、模型候选和处理结果；GUI 显示
“已完成（N 条需复核）”。没有风险项时报告数量为 0，重跑会刷新报告。含复核项的结果不写入
成功翻译清单，`--resume` 会重跑翻译；同时保留 WAV／日文字幕等中间产物供复核，即使设置了
`final_only`。这不代表人工校对通过，也不能发现所有语义错误。模型运行异常、文件冲突、
磁盘写入失败等仍会停止任务，已有最终 SRT 不会被部分译文覆盖。旧版翻译缓存及缺少 VAD
身份的 ASR 清单会失效，首次续跑需重新生成对应阶段。

ASS 始终重新生成（耗时极短，不占 GPU）；如果加了 `--quality-report`，质量报告也会重新
生成。`--resume` 会在音频清单有效时复用 WAV；单独使用 `--reuse-existing-audio` 仍保留
显式强制复用现有 WAV 的兼容行为：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --bilingual --resume
```

### GUI 集成事件与取消

主流水线可以额外写出逐行刷新、UTF-8 编码的 JSONL 事件，供桌面 GUI 实时读取。该功能
不改变默认终端输出；`--event-log` 和 `--cancel-file` 是单次运行控制参数，也不会出现在
`--print-config` 生成的可复用配置中：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ \
  --event-log work/gui-events.jsonl \
  --cancel-file work/gui-cancel.requested
```

事件覆盖批任务、单视频以及 `extract`、`asr`、`translate`、`ass`、`quality`、`cleanup`
阶段的开始、完成、跳过、失败和取消状态，并带任务/阶段序号。模型内部没有可靠百分比时，
事件不会伪造百分比。

调用方创建 `--cancel-file` 指定的文件即可请求取消。流水线会终止当前 FFmpeg、ASR 或翻译
子进程，停止后续阶段和任务，以退出码 130 结束，并保留日志和可用于续跑的中间产物；取消
音频抽取时产生的不完整 `.part` 文件会删除。调用方应为每次运行使用新的取消文件路径，且
在启动前保证该路径不存在。

### 桌面 GUI

Windows 用户可从
[最新 Release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)
下载绿色版。下载全部 `jp2zh-video-subs-windows-x64-cuda-program.7z.*`
分卷，放在同一目录并从 `.7z.001` 解压，然后按 Release 内的
`INSTALL-CN.txt` 操作。双击 `jp2zh-subtitle-tool.exe`，选择识别模型和字幕语言，
再用“管理模型…”下载当前配置所需模型。程序根目录的 `hf.cmd` 也可手动下载。
包内附带 Python、FFmpeg 和 CUDA 运行库，系统需有可用的 NVIDIA 驱动。模型权重需单独下载。

从源码运行 GUI 时，图形依赖独立于基础命令行环境：

```bash
python -m pip install -r requirements-gui.txt
python scripts/run_gui.py
```

主窗口支持：

- 拖入一个或多个视频、拖入文件夹并可选递归扫描；
- 任务去重、移除和清空。失败或取消的任务可通过“重试失败项”重新排队。
- Anime/Qwen ASR、简体中文/繁体中文/实验性英文字幕目标、兼容的 GalTransl/Sakura/Sugoi 翻译模型选择及本地文件完整性提示。选择“仅日文 SRT”时，“管理模型…”只选听写所需模型。
- 可从“管理模型…”打开模态下载窗口：选择当前配置或全部缺失模型，切换
  Hugging Face 官方站/第三方 HF-Mirror，可选填仅供模型下载使用且不需要认证的
  HTTP/HTTPS 代理，并按界面顺序逐个下载；默认优先使用 Hugging Face/Xet 并在失败时
  明确提示已自动后备，也可取消该选项直接使用兼容 HTTP；取消下载后保留断点续传文件，
  界面显示本次会话的平均速度和可展开详情；已安装模型可手动勾选后重新下载，或经二次
  确认后删除整个模型目录；共享 Xet 下载缓存可以单独打开或清空，不会删除已安装模型；
  模型下载期间不能操作主窗口，视频流水线运行期间也不能打开模型管理；
- 输出/工作目录、双语 ASS、质量报告、断点续跑、字幕复制和显存档位；
- 后台检测并显示 PyTorch ASR、ONNX Runtime 语音切分和 llama.cpp 翻译的 CUDA 支持状态。
  未手动选档时按显卡总容量建议档位。启动队列前重新读取 CUDA 可用显存，容量或余量不足时提示并阻止启动；
- 翻译上下文/批大小、自动换行、系统字体下拉框、中文/日文字号和调色板颜色集中在独立的
  双标签高级设置窗口；
- 三档成功后清理策略、实时阶段进度、完整日志和取消；
- 自动记忆窗口、模型和常用参数设置。

#### 显存档位

| 显存档位 | 听写批量 | 翻译设置 |
| --- | ---: | --- |
| 12 GiB 及以上 | 24 | 可选全部兼容模型，翻译全 GPU。 |
| 10 GiB | 24 | GalTransl 7B 全 GPU，最低 7 GiB 可用显存。 |
| 8 GiB | 24 | GalTransl 7B 全 GPU，使用较小的推理缓冲，最低 7 GiB 可用显存。 |
| 6 GiB | 8 | GalTransl 7B 的 18 层放到 GPU，其余由 CPU 分担，最低 5 GiB 可用显存。 |

10、8、6 GiB 档只支持 Anime 听写。需要翻译时可选 GalTransl，简体和繁体都适用。仅生成
日文时只检查 Anime 听写显存，最低需要 4 GiB **可用显存**。档位标注的是显卡总容量，
实际可用显存会受系统和其他程序影响。

GUI 会禁用不支持的模型选项和超出检测容量的档位。如果切到低档时已选了不兼容的模型，
界面会保留原选择并禁止开始，直到用户改用兼容模型或档位。开始时会重新检测可用显存，
主要推理阶段前也会检查。遇到显存不足而暂停，可以释放显存或调整设置，再点“继续未完成任务”。
低档占用和暂停恢复已在原生 Windows RTX 5080 上验证。实体 6、8 GiB 显卡仍待复测。

CLI 可用 `--vram-profile 12|10|8|6` 让档位设置接管 ASR 批大小。如需手动设置批大小，省略档位参数。

#### 队列方式与恢复

- “逐个视频完成”是默认模式。每部视频依次执行完整流程，成品逐个交付。
- “按阶段处理整队列”先完成音频抽取，再依次运行听写、翻译和成品输出。在对应阶段复用模型，
  GPU 推理依然逐部视频执行。音频提取默认 1 路，按阶段时可选择 2 路。机械盘优先用 1 路。
- 单个源文件失败时，其余可运行任务继续。重新打开 GUI 会恢复未完成任务。含已验证产物的任务
  可启用“复用已完成阶段”再运行。右键选择“用当前设置重新处理”可将该任务放回队列。
  实测耗时及恢复边界见[按阶段处理队列](STAGED_QUEUE_PLAN.md)。

阶段进度通过 JSONL 事件更新。后端仅能报告阶段边界时，界面显示已完成的阶段。
缺少 `models\whisperseg\model.onnx`
时，设备栏显示“语音切分 未检测（缺少模型）”；模型存在时才创建真实 ONNX Runtime
会话并区分 CUDA、CPU 和检测失败。更改模型文件后点击“刷新”重新检测。
本版包含 GUI 模型管理器；`hf.cmd` 仍可作为手动下载模型的备用方式。

模型管理器调用的是本项目自己的 `scripts/download_models.py`，它和 Hugging Face 官方
CLI 的根目录包装器 `hf.cmd` 不是同一条命令。`--download-backend auto|compat` 只属于
项目下载器，不能附加到 `hf.cmd download`。Windows 绿色开发包可在程序根目录执行：

```powershell
runtime\python.exe app\scripts\download_models.py --root . --model anime-whisper --source mirror --download-backend compat --proxy http://127.0.0.1:7890
```

源码环境使用 `python scripts/download_models.py`，其余参数相同。`--model` 可以重复，
以目录顺序依次下载多个模型；`auto` 对应 GUI 默认勾选的 Hugging Face/Xet 优先模式，
`compat` 对应取消勾选后的兼容 HTTP 模式。GUI 和项目下载器都从统一目录读取经过筛选的
文件清单及固定 upstream revision；远端 metadata 解析不到该 revision 时会在传输前失败。

“复用已完成阶段（断点续跑）”会验证输入、模型、完整阶段参数和产物哈希清单，只跳过
全部匹配的 WAV、日语 SRT 和译文字幕；更换模型或识别/翻译参数会自动使对应阶段失效，
不需要手动关闭断点续跑。旧产物没有清单时会重跑一次。长字幕自动换行的默认阈值 20
表示超过 20 个可见字符时尝试在靠近中间的句末标点处分成两行；没有合适标点时不会硬拆，
关闭该开关等价于 `--display-wrap-max-chars 0`。
GUI 中手动填写的相对输出／工作目录，在启动任务时按 GUI 的当前工作目录转为绝对路径，
子进程、进度读取与取消操作使用同一组路径。

### 输出日文 SRT

只需要原语字幕时，在字幕语言中选“仅日文 SRT”。流程结束于听写和可选的 ASR 质量报告，
只需安装识别模型。需要译文并同时保存原语字幕时，选择目标语言后勾选“同时保存日文 SRT”。
独立日文字幕使用 `.ja.srt` 后缀，适用“复制字幕到视频目录”，也会在成功后清理中间产物时保留在输出目录。
译文模式启用双语 ASS 时，复制到视频旁的是 ASS 和选定的独立日文 SRT。关闭双语 ASS 时，
则复制译文 SRT 和选定的独立日文 SRT。主输出目录内会保留所有选定成品。

```bash
# 只听写日文，使用 6 GiB 档位
python scripts/video_to_zh_srt.py path/to/input.mp4 --japanese-only --vram-profile 6
# 生成译文，并另存日文字幕
python scripts/video_to_zh_srt.py path/to/input.mp4 --output-japanese
```

### 双语 ASS 与样式

默认输出双语字幕（译文在上，日文在下）。若只想要目标语言 SRT，用 `--no-bilingual`：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --no-bilingual
```

自动命名会生成 `outputs/input.zh-s.ass`、`.zh-t.ass` 或 `.en.ass` 并拷贝到输入视频同目录。双语模式下，视频同目录只放 ASS、**不放 SRT**；`outputs/` 里 SRT 和 ASS 都保留。SRT 无法可靠地为每一行单独设置样式，所以双语输出用 ASS 格式：目标语言那行更大、有颜色，日文那行更小、灰白色。现有 `--bilingual-zh-*` 参数名为兼容旧命令保留，但作用对象是目标语言顶行。下面那行日文来自参与翻译的日语 SRT（`.ja.srt`），两行逐条对齐。

双语模式下还可**按说话人性别给目标语言顶行上色**（默认关闭，加 `--colour-by-speaker` 开启）。只有置信度高于 `--gender-confidence`（默认 0.6）的字幕才上色；日文底行始终灰白。

调整最终中文字幕和双语 ASS 的显示留白：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

这些参数只影响最终目标语言 SRT 和生成的 ASS。日语 SRT 仍保持真实
语音时间，所以质量分析不受影响。单独运行翻译脚本时默认是 `0/0`，
保持向后兼容；一键流程默认是 `0.5/1.5`。

对已经跑完的一批视频，只基于现有产物刷新时间轴和 ASS，不重新识别、不重新翻译：

```bash
python scripts/retime_existing_subtitles.py path/to/videos/ \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

这个脚本默认读取 `outputs/<名称>.zh-s.srt`（也兼容旧 `.zh.srt`）和匹配的日语 SRT：
`work/<名称>/<名称>.ja.srt`。
它会生成 `outputs/<名称>.retimed.zh-s.srt/.ass`，并把新的 ASS 复制到视频同目录
`<名称>.zh-s.ass`。繁体或英文加 `--target-language zh-Hant|en`。先用 `--dry-run`
可以只检查匹配关系；加 `--no-copy-to-video-dir` 则只写 `outputs/`，不覆盖视频同目录字幕。
处理主流水线递归生成的产物时，对相同输入根目录加 `--recursive`，并沿用原来的
`--output-dir`／`--work-dir`。工具会保留相对子目录查找并写入结果，避免不同子目录的同名
视频串用字幕；递归模式下不会退回平铺目录查找同名字幕。
Windows 原生运行时直接使用 `E:\videos\sample.mp4` 等盘符路径；仅在 WSL 环境中将这类
输入转换成 `/mnt/e/videos/sample.mp4`，普通 Linux 不执行盘符转换。

### 翻译和资源调参

如果发现翻译把前文一起输出，可以关闭翻译上下文：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --context-size 0
```

如果 Qwen 显卡显存不够，降低 ASR 批大小：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --qwen-batch-size 8
```

## 单步运行

用共用 Qwen/anime 子脚本跑默认 anime 识别：

```bash
python scripts/transcribe_ja_srt_qwen.py work/input/input.wav \
  work/input/input.ja.srt \
  --text-backend anime \
  --text-model models/anime-whisper \
  --timestamp-mode aligner_fallback \
  --forced-aligner models/Qwen3-ForcedAligner-0.6B \
  --vad-backend whisperseg \
  --whisperseg-model models/whisperseg/model.onnx
```

或直接跑 Qwen 对比后端：

```bash
python scripts/transcribe_ja_srt_qwen.py work/input/input.wav \
  work/input/input.ja.srt \
  --text-backend qwen \
  --model models/Qwen3-ASR-1.7B \
  --forced-aligner models/Qwen3-ForcedAligner-0.6B
```

想离线快速调后处理参数，可以先用 `--raw-output work/input/input.raw.json` 把原始
ASR + 对齐器结果导出一次，之后用 `--from-raw work/input/input.raw.json` 跳过模型直接
重建字幕。

已有日语 SRT，用默认 GalTransl 翻译：

```bash
python scripts/translate_srt_galtransl.py work/input/input.ja.srt \
  --output outputs/input.zh-s.srt \
  --context-size 6 \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

或用 Sakura-14B 翻译：

```bash
python scripts/translate_srt_sakura.py work/input/input.ja.srt \
  --output outputs/input.zh-s.srt \
  --context-size 6 \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

已有日语 SRT，用 Sugoi 翻译为实验性英文（建议人工复核）：

```bash
python scripts/translate_srt_sugoi.py work/input/input.ja.srt \
  --output outputs/input.en.srt \
  --batch-size 10 \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

把简体 SRT 转为通用繁体：

```bash
python scripts/convert_srt_opencc.py outputs/input.zh-s.srt \
  --output outputs/input.zh-t.srt --config s2t
```

用对齐的日语和中文 SRT 生成双语 ASS：

```bash
python scripts/make_bilingual_ass.py \
  --target-srt outputs/input.en.srt \
  --ja-srt work/input/input.ja.srt \
  --output outputs/input.en.ass
```

生成质量报告：

```bash
python scripts/quality_report.py \
  --ja-srt work/input/input.ja.srt \
  --target-srt outputs/input.en.srt \
  --target-language en \
  --audio work/input/input.wav \
  --output work/input/input.quality.txt
```

质量报告中的音频覆盖率检查可以使用 `--vad-backend metadata`、`whisperseg` 或 `auto`。ASR 元数据里已有 speech regions 时用 `metadata`；要匹配 anime 主线时用 `whisperseg`。

报告是结构与风险检查，不是自动准确率评分。新报告区分 `missing`、`empty`、`invalid`、`partial_invalid`、`valid` 等输入状态；有效空字幕会检查音频全长的空窗，缺失或损坏输入不会冒充空字幕评分。VAD 覆盖只提示风险，不能证明对白被正确识别。

比较短片段字幕时，明确参考证据等级：

```bash
python scripts/evaluate_subtitles.py \
  --reference work/evaluation/reference.ja.srt \
  --candidate work/evaluation/candidate.ja.srt \
  --reference-kind context_reviewed \
  --output work/evaluation/comparison.json \
  --html work/evaluation/comparison.html
```

`context_reviewed` 是文本上下文校对稿，`model_output` 是模型初稿；两者只报告参考稿文本差异，`true_cer` 保留为 `null`。只有确实核对过原音的参考才使用 `audio_verified`；时间边界也确实核对过时才加 `--boundaries-verified`。拆句、并句按有序句组对应，短回答、长音和重复仍纳入文本检查。该工具面向短片段；超出计算预算的全片会明确报告不可评估，不应绕过限制当作全片准确率。

`subtitle_benchmark.py` 默认也使用上述证据规则；旧窗口共识算法仅通过 `--legacy-agreement` 显式启用。`quality_report.py` 为兼容旧 JSON 读取程序仍保留旧召回字段，但标记为废弃的模型一致性线索，不能据此选模型。历史 Stage 6 工具的 `--skip-existing` 现在要求输入、模型、配置、代码、运行环境和输出摘要匹配；旧的未记录来源输出会被拒绝复用，并保留原文件。

只翻译前 N 条，方便调试：

```bash
python scripts/translate_srt_galtransl.py work/input/input.ja.srt \
  --output outputs/input.sample.zh.srt \
  --limit 20
```

## CUDA 验证

验证 `llama-cpp-python` 是否启用了 CUDA：

```bash
python - <<'PY'
import llama_cpp
info = llama_cpp.llama_print_system_info()
print(info.decode() if isinstance(info, bytes) else info)
PY
```

如果输出里能看到 `CUDA`、`CUDA0` 或 `offloaded ... layers to GPU`，说明翻译模型可以使用 GPU。

## 常见问题

### 模型文件缺失

如果报错类似：

```text
Missing Qwen ASR model: .../models/Qwen3-ASR-1.7B
Missing Qwen forced aligner: .../models/Qwen3-ForcedAligner-0.6B
Missing GalTransl model: .../models/Sakura-GalTransl-7B-v3.7-GGUF/Sakura-Galtransl-7B-v3.7.gguf
```

按 [README.md 的下载模型](../README.md#下载模型) 一节重新下载，并确认目录名和文件名没有改动。默认主线需要 anime-whisper、
WhisperSeg、Qwen forced aligner 和 GalTransl；Qwen ASR 模型只在 `--asr qwen` 时需要；
Sakura 模型只在 `--translator sakura` 时需要；Sugoi 模型只在英文目标时需要。OpenCC
是程序依赖，不是模型，源码安装随 `requirements.txt` 安装，Windows 绿色包会直接内置。
也可点模型状态旁的“管理模型…”下载或续传；程序根目录下的 `hf.cmd` 可用于手动安装。

### 翻译速度很慢

通常是 `llama-cpp-python` 没有启用 CUDA，或者 GPU 显存不足导致部分层在 CPU 上运行。先按“CUDA 验证”检查。如果无法使用 GPU，可以继续用 CPU 跑，但长视频会很慢。

如果是 Qwen ASR 阶段 CUDA 显存不足，降低 `--qwen-batch-size`（默认 `24`）。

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

先查看质量报告里的 `suspicious_adjacent_duplicates`、`japanese_kana_left` 和 `possible_japanese_or_traditional_left`。ASR 阶段会按词级时间戳切分过长内部空隙，并合并很短的相邻片段；翻译阶段把上下文作为对话历史传入（当前轮只放当前句），从源头避免把上一句翻进来。默认的 GalTransl 翻译（以及 Sakura）还会逐句自纠两类失败：译文残留日文假名时最多无历史重试两次（第二次带采样扰动）；译文与上一条相同但原文不同时，带重复惩罚无历史重试一次——如果模型坚持原译则保留重复（不同原文本来就可能共享同一个译法）。`possible_japanese_or_traditional_left` 是针对纯汉字日文残留或非简体字符的保守复查提示，不会自动过滤字幕。
