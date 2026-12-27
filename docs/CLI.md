# 命令行用法

[文档目录](README.md) · [源码安装](INSTALL.md) · [配置与默认值](CONFIGURATION.md)

## 快速上手

在仓库根目录运行。输入可以是单个视频或视频目录，默认使用 Anime + GalTransl 生成简体中文字幕。

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4"
python scripts/video_to_zh_srt.py "path/to/videos/" --recursive --resume
python scripts/video_to_zh_srt.py "path/to/input.mp4" --help
```

Windows 绿色包也可以在程序根目录用 `runtime\python.exe app\scripts\video_to_zh_srt.py` 运行。选项以该包的 `--help` 为准。

## 输出文件

以 `input.mp4` 为例。简体、繁体和英文的译文分别使用 `.zh-s`、`.zh-t` 和 `.en`。

| 选项 | 输出目录（默认 `outputs/`） | 视频旁默认的副本 |
| --- | --- | --- |
| 默认 | `input.zh-s.srt`、`input.zh-s.ass` | ASS |
| `--no-bilingual` | `input.zh-s.srt` | 译文 SRT |
| `--output-japanese` | 选定的译文成品，另存 `input.ja.srt` | 另复制日文 SRT |
| `--japanese-only` | `input.ja.srt` | 日文 SRT |

`--japanese-only` 只需识别模型，流程跳过翻译和双语 ASS。中间 WAV、ASR 结果和日志保存在 `work/<视频名称>/`。选择 `--no-copy-to-video-dir` 时，成品只保存在输出目录。

待复核条目及候选写入译文旁的 `.review.json`。中文翻译启用术语表时，还可查看 `.terms.txt`。开启质量报告后，每个视频的报告写入工作目录，摘要追加到 `work/metrics.jsonl`。

## 常用操作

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
锁目录位于用户的 `~/.cache/jp2zh-video-subs/locks/`，同一用户下的源码和绿色版共用。

批量处理时指定输出目录：

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --output-dir outputs
```

直接处理目录时按文件大小升序处理，单路预先抽取下一部视频的音频。可用 `--recursive` 扫描子目录。WSL 访问 Windows 盘可使用 `/mnt/d/Videos` 之类的挂载路径。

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

### 繁体用语与术语表

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant --opencc-config s2twp
python scripts/video_to_zh_srt.py path/to/input.mp4 --glossary path/to/terms.txt
```

繁体默认使用 OpenCC `s2t`，可选择 `s2tw`、`s2twp` 或 `s2hk`。GalTransl 和 Sakura 支持外部术语表，可用 `原文->译文 #备注`、TSV 或 JSON。外部表覆盖同名内置词条。如需仅使用外部表，加 `--no-glossary`。

## 双语 ASS 与样式

默认输出双语字幕（译文在上，日文在下）。若只想要目标语言 SRT，用 `--no-bilingual`：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 --no-bilingual
```

ASS 顶行显示译文，底行显示参与翻译的日文。兼容参数 `--bilingual-zh-*` 都作用于译文顶行。字幕复制规则见[输出文件](#输出文件)。

双语模式下也可用 `--colour-by-speaker` 按说话人性别为译文顶行着色。此选项需要声纹模型，置信度阈值由 `--gender-confidence` 设置，默认 0.6。[下载可选模型](INSTALL.md#下载模型)

调整最终中文字幕和双语 ASS 的显示留白：

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4 \
  --lead-out-seconds 0.5 \
  --min-display-seconds 1.5
```

这些参数调整最终译文 SRT 和 ASS 的显示时间。日文 SRT 保留识别出的语音时间。独立翻译脚本的显示设置默认为 `0/0`，一键流程默认为 `0.5/1.5`。可用 `--display-wrap-max-chars` 调整显示换行阈值，`0` 关闭。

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

## 显存档位

`--vram-profile 12|10|8|6|4` 接管 ASR 批大小及翻译显存设置。低于 12 GiB 的档位支持 Anime + GalTransl 7B 或仅用 Anime 生成日文 SRT。4 GiB 档还会覆盖 `--anime-dtype`，以 FP16 对齐，听写批量为 4，翻译使用 6 个 GPU 层和 `n_ubatch=128`。如需手动调整 ASR 批大小或精度，请省略档位参数。[各档位及最低可用显存](WINDOWS.md#显存档位与批量处理)

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4" --vram-profile 4 --resume
python scripts/video_to_zh_srt.py "path/to/input.mp4" --japanese-only --vram-profile 4
```

使用显存档位时，程序会在加载模型前检查可用显存。多卡机器上，`--anime-device cuda:1` 或 `--qwen-device cuda:1` 指定听写和对齐使用的设备。WhisperSeg 与翻译仍使用默认 GPU。可在工作目录的 `pipeline.log` 查看对应阶段的设备、可用显存和最低要求。

## 续跑、报告和清理

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4" --resume --quality-report
python scripts/video_to_zh_srt.py "path/to/input.mp4" --cleanup-policy final_only
```

- `--resume` 校验源视频、阶段输入、模型、配置和产物摘要，再复用有效阶段。改变翻译设置时可保留有效听写结果。缺少对应清单时会重新计算。`--reuse-existing-audio` 则是显式使用已有 WAV 的选项。
- `--quality-report` 生成结构和覆盖率报告，默认优先使用已有 ASR 语音区间。可用 `--quality-vad-backend` 指定 `metadata`、`whisperseg` 或 `auto`。报告用于定位风险。每部视频的 `pipeline.log` 用 `[quality]` 标识检查步骤，用 `[output]` 记录导出、复制、校验和清理等操作及用时。
- `--cleanup-policy` 可选 `keep_all`（默认）、`delete_audio` 和 `final_only`。最后一项会清理已知的中间音频和听写文件，保留成品、质检和日志。清理前失败、取消或需复核时保留相关中间产物。按阶段和仅日文任务清理中断时，可保留工作目录并用 `--resume` 校验成品后继续。
- 请保留译文旁的 `.review.json`，即使待复核数为零。报告丢失或损坏时，按阶段续跑会尝试从已校验的翻译快照恢复，缺少有效快照时重新翻译。
- 空译文、假名残留或重复等风险会触发重试。仍需复核时，详情在 `.review.json`，不能恢复的条目可见 `【翻译待复核】` 或 `[Translation needs review]`。重新处理含待复核译文的视频时，即使使用 `--resume` 也会重试翻译。

[单步工具](development/STAGE_TOOLS.md) · [常见故障](TROUBLESHOOTING.md)
