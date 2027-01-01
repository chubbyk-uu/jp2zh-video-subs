# jp2zh-video-subs v0.1.5

## 本版更新

- 标准 Windows 绿色版新增 **4 GiB 显存档位（试用）**，支持 Anime 仅日文听写，或搭配 GalTransl 7B 生成中文和双语字幕。听写批量为 4，对齐使用 FP16，翻译仅将 6 层放在 GPU，其余由 CPU 分担。
- 程序在模型加载和切换前检查显存，区分架构不支持与可用显存不足。按阶段处理失败时可在工作目录的 `pipeline.log` 中查看详细异常。
- 修复部分重复数字和短句被误删的问题，限制跨场景合并后的语音片段长度。质检会忽略仅由句末逗号和句号引起的重复提示。
- 加强续跑校验，避免复用已被替换的音频、字幕或损坏的复核报告。旧任务升级后首次续跑可能重新听写。已有模型可继续使用。

4 GiB 档要求 sm_75 或更高架构，开始时至少需要 3 GiB 可用显存。翻译速度受 CPU 性能影响。已在 16 GiB 显卡上用此档完成两部长片测试，尚未在 4 GiB 实卡上验证。

> [!WARNING]
> **GTX 16 系列兼容性提醒**
>
> 有 GTX 1660 SUPER 用户反馈，v0.1.5 使用 Anime Whisper 时，任务显示完成但字幕为空。原因及其他受影响型号仍待确认。建议先用有清晰日语对白的短片验证日文 SRT。[排查与反馈方法](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md#gtx-16-系列字幕为空)

## Windows 下载与升级

下载全部 `jp2zh-video-subs-windows-x64-cuda-program.7z.*` 分卷，放在同一目录，从 `.7z.001` 开始解压，再运行 `jp2zh-subtitle-tool.exe`。升级请解压到新目录，并将原有 `models` 目录复制过去。程序包内置运行库，模型权重单独下载。用 `SHA256SUMS.parts` 校验分卷，`SHA256SUMS` 校验重组后的整包。[Windows 使用手册](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md)

## What's new

- The standard Windows build adds an **experimental 4 GiB profile** for Anime transcription with optional GalTransl 7B Chinese translation and bilingual subtitles. It uses batches of four, FP16 alignment and six GPU translation layers. The CPU handles the remaining layers.
- Memory checks run before loading and switching models. The app distinguishes unsupported GPUs from low free memory. Check the work folder’s `pipeline.log` for staged queue errors.
- Improved handling of repeated digits, short replies and speech spanning scene boundaries. Quality checks ignore duplicate warnings caused solely by trailing commas and full stops.
- Resume checks detect changed audio, subtitles and invalid review reports. Older jobs may need a fresh transcription on first resume. Existing models can be reused.

The 4 GiB profile requires sm_75 or newer and at least 3 GiB free at startup. Translation speed depends on CPU performance. Two long videos completed on a 16 GiB GPU using this profile. Verification on a physical 4 GiB card is still pending.

> [!WARNING]
> **GTX 16 series compatibility**
>
> A GTX 1660 SUPER user reported that Anime Whisper jobs finished with empty subtitles in v0.1.5. The cause and impact on other GPUs are still under investigation. Check the Japanese SRT on a short clip with clear Japanese dialogue first. [Troubleshoot or report empty subtitles](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md#empty-subtitles-on-gtx-16-series-cards)

## Windows download and upgrade

Download every `jp2zh-video-subs-windows-x64-cuda-program.7z.*` volume, place them in the same folder, and extract from `.7z.001`. Run `jp2zh-subtitle-tool.exe`. For upgrades, extract to a new folder and copy your existing `models` folder. Model weights are downloaded separately. Use `SHA256SUMS.parts` to verify the volumes and `SHA256SUMS` to verify the reassembled archive. [Windows user guide](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md)
