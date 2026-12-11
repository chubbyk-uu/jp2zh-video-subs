# jp2zh-video-subs v0.1.3

Windows x64 CUDA 绿色版与源码版更新。现有模型可继续使用。

- GUI 会保存未完成队列。源视频所在的磁盘暂时离线时，任务会保留并显示提示，其余任务可继续运行。
- GUI 可查看翻译复核和术语报告。报告损坏时会显示错误提示，续跑只关联已验证的术语报告。
- 增加自定义术语表、繁体中文转换预设及翻译推理设置。改进字幕恢复、模型下载和 Windows 启动的可靠性。

将两个 `.7z` 分卷放在同一目录，从 `.7z.001` 开始解压。启动 `jp2zh-subtitle-tool.exe`。
升级时可将旧目录的 `models` 复制到新目录。安装步骤见 `INSTALL-CN.txt`。

Windows x64 CUDA portable and source release. Existing model downloads can be reused.

- The GUI saves unfinished jobs. Jobs whose drives are temporarily offline stay in the queue while available jobs still run.
- The GUI displays translation review and terminology reports. It shows an error for unreadable reports and associates only verified terminology reports with resumed runs.
- Added custom glossaries, Traditional Chinese conversion presets, and translation inference settings. Improved subtitle recovery, model downloads, and Windows launcher reliability.

Place both `.7z` volumes in the same directory and extract from `.7z.001`. Run `jp2zh-subtitle-tool.exe`.
When upgrading, copy your existing `models` directory into the new folder. See `INSTALL-EN.txt` for setup instructions.
The program archive ships with an empty `models` directory. Verify each volume with `SHA256SUMS.parts` and the reassembled archive with `SHA256SUMS`.

[Windows 使用手册](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS.md) · [Windows user guide](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md) · [旧版发布说明 / Earlier releases](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/archive/WINDOWS_RELEASES.md)
