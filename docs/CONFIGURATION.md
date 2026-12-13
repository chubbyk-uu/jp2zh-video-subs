# CLI 配置与默认值

[文档目录](README.md) · [命令行示例](CLI.md) · [后端选择](BACKENDS.md)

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

如需固定显存档位，可以在 TOML 中单独设置 `vram_profile = 4`。可选值为 `4`、`6`、`8`、`10`、`12`。低于 12 的档位请使用 `asr = "anime"`，翻译时使用 `translator = "galtransl"`。档位优先于手动批大小，4 GiB 档还固定使用 FP16 对齐。省略此项即可手动配置。[显存档位说明](CLI.md#显存档位)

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
- Qwen context 模式：默认 `--qwen-whisperseg-context-mode none`。`merge` 可用于实验，较长的合并窗口曾增加幻觉。`--qwen-scene-asr-pad-seconds 0.35` 只控制 semantic scene 的 WhisperSeg 切分窗口，最终 Qwen job 按已确定的语音帧或合并窗口的首尾切音频。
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

不要把 Qwen `vad_only` 定时和 `merge` 上下文一起开。这个诊断模式没有
aligner ownership filter，Qwen 从邻近上下文里听到的文本可能再次落到当前 VAD
区域里，形成整句重复。只在需要隔离“文本识别质量”和“forced aligner 行为”时使用
`--asr qwen --qwen-timestamp-mode vad_only --qwen-whisperseg-context-mode none`；正式跑
Qwen 字幕时保持默认的 `aligner_fallback + context none` 路径，除非正在显式测试
`merge`。
