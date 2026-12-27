# 单步与评估工具

[开发与测试](README.md) · [命令行用法](../CLI.md)

以下命令在源码仓库根目录执行。完整流程用于日常生成字幕，单步工具适合调试已有 WAV 或 SRT。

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

用对齐的日语和译文 SRT 生成双语 ASS：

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

## GUI 集成事件与取消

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

质量检查的 `stage_progress.status_key` 使用 `quality_*`，重新分析音频时可从
`status_args.current` 和 `status_args.total` 获取分块进度。额外的 `job_progress` 事件
用 `status_key` 表示准备、导出、复制、校验、清理或保存记录等操作，不增加阶段总数。
其中的 `outputs` 只列出当时已生成的字幕。调用方应同时检查 `job_completed` 和进程退出状态。
GUI 使用系统临时目录中的独立队列目录交换事件与取消请求，任务日志仍在工作目录中。

调用方创建 `--cancel-file` 指定的文件即可请求取消。流水线会终止当前 FFmpeg、ASR 或翻译
子进程，停止后续阶段和任务，以退出码 130 结束，并保留日志和可用于续跑的中间产物；取消
音频抽取时产生的不完整 `.part` 文件会删除。调用方应为每次运行使用新的取消文件路径，且
在启动前保证该路径不存在。
