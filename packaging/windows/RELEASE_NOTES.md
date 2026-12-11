# jp2zh-video-subs v0.1.4

## 本版更新

- Windows GUI 增加“按阶段处理整队列”。同一阶段复用语音切分、听写、对齐和翻译模型。抽取音频默认 1 路，可选 2 路。“逐个视频完成”仍为默认模式。
- 增加 12 GiB 及以上、10 GiB、8 GiB、6 GiB 四档显存设置。低三档支持 Anime 听写和 GalTransl 翻译。程序会检查显卡容量与可用显存，显存不足暂停后可继续任务并复用有效阶段。
- 支持“仅日文 SRT”，只执行听写和定时。翻译时也可勾选“同时保存日文 SRT”。界面会显示成品文件及其复制位置。
- 改进 Qwen 对齐和断句、队列取消和重启恢复、成品校验及同名任务的处理。
- 新增 GitHub 上可直接查看的中英文 Windows 手册。

## Windows 下载与升级

下载全部 `jp2zh-video-subs-windows-x64-cuda-program.7z.*` 分卷，放在同一目录，从 `.7z.001` 开始解压，再运行 `jp2zh-subtitle-tool.exe`。升级请解压到新目录，并将原有 `models` 目录复制过去。程序包内置运行库，模型权重单独下载。用 `SHA256SUMS.parts` 校验分卷，`SHA256SUMS` 校验重组后的整包。[Windows 使用手册](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md)

## What's new

- Process an entire queue by stage to reuse ASR and translation models. Audio extraction offers one or two workers. Finishing one video at a time remains the default.
- Choose a 12+ GiB, 10 GiB, 8 GiB, or 6 GiB GPU memory profile. The three lower profiles support Anime ASR and GalTransl. The app checks GPU capacity and available memory, and can resume verified work after GPU memory interruptions.
- Export Japanese SRT alone without loading a translator, or save it alongside translated output. The GUI shows which files will be written and copied.
- Improved Qwen timing, queue cancellation and restart recovery, final-file validation, and handling of conflicting output names.
- Read the Windows setup, usage, and troubleshooting guides directly on GitHub.

## Windows download and upgrade

Download every `jp2zh-video-subs-windows-x64-cuda-program.7z.*` volume, place them in the same folder, and extract from `.7z.001`. Run `jp2zh-subtitle-tool.exe`. For upgrades, extract to a new folder and copy your existing `models` folder. Model weights are downloaded separately. Use `SHA256SUMS.parts` to verify the volumes and `SHA256SUMS` to verify the reassembled archive. [Windows user guide](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md)
