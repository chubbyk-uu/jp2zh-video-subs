# Local Japanese Video Subtitle Tool

[中文](README.md) | English

Generate Simplified Chinese, Traditional Chinese, or experimental English subtitles from Japanese videos. The default output includes a translated SRT and a bilingual ASS. The tool also supports Japanese-only SRT output. Transcription, alignment, and translation run locally after the models are installed.

| What you want to do | Start here |
| --- | --- |
| **Set up Windows and create your first subtitles** | **[Windows portable user guide](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md)** · [Download the latest portable release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) |
| Run from source on Linux or WSL | [Source setup and model downloads](docs/INSTALL-EN.md) |
| Run a batch or adjust pipeline options | [CLI guide](docs/CLI.md) · [Configuration and defaults](docs/CONFIGURATION.md) (Chinese) |
| Check why progress stays at 99% | [Current step, task log and diagnostics](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md#reading-progress-between-95-and-99) |
| Find troubleshooting, model comparisons, or development notes | [Documentation index](docs/README.md) |

## Desktop GUI

The Windows portable package includes Python, FFmpeg, and the CUDA runtime. Extract from `.7z.001`, double-click `jp2zh-subtitle-tool.exe`, and use **Manage models…** to download the models for your configuration. Open `INSTALL-EN.txt` in the program folder for offline setup instructions.

![Windows GUI in English with Japanese SRT only selected at the 6 GiB GPU memory profile](docs/images/gui-en.png)

The screenshot shows demo jobs. The **experimental 4 GiB profile** in v0.1.5 supports Anime transcription and optional Chinese translation with GalTransl 7B. The CPU handles most translation layers, so translation takes longer. See the [Windows guide for GPU requirements](docs/WINDOWS-EN.md).

## Command-line quick start

Install the dependencies and models, then run the command from the repository root. The default pipeline uses Anime Whisper, WhisperSeg, Qwen Forced Aligner, and GalTransl 7B. [Source setup](docs/INSTALL-EN.md) · [Model and language combinations](docs/BACKENDS.md)

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4"
```

The default run saves `.zh-s.srt` and `.zh-s.ass` to `outputs/` and copies the ASS beside the video. Audio and transcription intermediates are stored in `work/`. See the Windows or CLI guide for other output options.

## License

The original project code uses the MIT license. Third-party code, dependencies, FFmpeg, and model weights are covered by their own terms. GalTransl and Sakura model licenses restrict commercial use. [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
