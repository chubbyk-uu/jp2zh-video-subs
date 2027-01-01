<div align="center">

# jp2zh-video-subs

**Fully local subtitle generation for Japanese videos**

Generate **Simplified Chinese, Traditional Chinese, experimental English**, or **Japanese-only SRT** subtitles locally, with translated SRT and bilingual ASS output by default.

[中文](README.md) | **English**

[![Release](https://img.shields.io/github/v/release/chubbyk-uu/jp2zh-video-subs?label=release)](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20x64%20%7C%20Linux%20%7C%20WSL-informational)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)

[Download Windows Portable](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) · [Windows Guide](docs/WINDOWS-EN.md) · [Source Setup](docs/INSTALL-EN.md) · [CLI Guide](docs/CLI.md) · [All Docs](docs/README.md)

</div>

---

Once models are downloaded, speech segmentation, transcription, forced alignment, and translation **all run locally**—no cloud APIs, and no video or subtitle text is uploaded.

## Quick Navigation

| What you want to do | Start here |
| --- | --- |
| **Set up Windows portable and create your first subtitles** | [Windows portable user guide](docs/WINDOWS-EN.md) · [Download latest release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest) |
| Run from source on Linux or WSL | [Source setup and model downloads](docs/INSTALL-EN.md) |
| Batch-process videos, tune options, or resume runs | [CLI guide](docs/CLI.md) · [Configuration and defaults](docs/CONFIGURATION.md) (Chinese) |
| Compare Anime vs. Qwen and translation backends | [Model and language combinations](docs/BACKENDS.md) (Chinese) |
| Progress stays at 95%–99% or hits an error | [Troubleshooting](docs/TROUBLESHOOTING.md) (Chinese) · [Current step and task log](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md#reading-progress-between-95-and-99) |

## Key Features

- **Dual ASR backends with forced alignment**: Defaults to **Anime Whisper + WhisperSeg + Qwen3-ForcedAligner**, tuned for soft speech and Japanese dialogue, with **Qwen3-ASR-1.7B** available for comparison. Automatically falls back to VAD timing when alignment collapses.
- **Multi-target translation & bilingual layout**: Supports Simplified Chinese (**GalTransl 7B** / **Sakura 14B**), Traditional Chinese (OpenCC `s2t`), experimental English (**Sugoi 14B Ultra**), and **Japanese-only SRT** (skips translation). Generates bilingual ASS (translation on top, Japanese below) with optional speaker-gender colouring.
- **Desktop GUI & staged batch queues**: Includes Simplified Chinese, Traditional Chinese, and English UIs, a built-in model manager, CUDA probes, glossary/OpenCC settings, and **Process queue by stage** to reuse loaded models across a batch with configurable extraction workers.
- **VRAM profiles & verified resume**: Offers 12+ / 10 / 8 / 6 / **4 GiB (experimental)** tiers with pre-load CUDA memory checks, provenance-verified resume checkpoints, and review reports.
- **Quality checks & private diagnostics**: Optional structural/risk quality report, terminology and review lists, and one-click redacted diagnostics (excluding file paths, subtitle text, and raw logs).

## Desktop GUI (Windows Portable)

The Windows portable package bundles **Python, FFmpeg, and the CUDA runtime**. Download all split volumes, extract starting from `.7z.001`, double-click `jp2zh-subtitle-tool.exe`, and open **Manage models…** to download the models required for your setup. See `INSTALL-EN.txt` in the program folder for offline instructions.

![Windows GUI in English with Japanese SRT only selected at the 6 GiB GPU memory profile](docs/images/gui-en.png)

> The screenshot shows demo jobs. The **experimental 4 GiB profile** added in v0.1.5 supports Anime Japanese-only transcription and optional Chinese translation with GalTransl 7B (the CPU handles most translation layers, so translation takes longer).

## Processing Pipeline

```text
Input Video
  └─▶ FFmpeg extracts 16 kHz mono WAV
        └─▶ Semantic scene cutting + WhisperSeg VAD
              └─▶ Japanese ASR (Anime Whisper / Qwen3-ASR)
                    └─▶ Qwen3-ForcedAligner word/char timing (VAD fallback)
                          └─▶ Local translation (GalTransl / Sakura / Sugoi, optional)
                                └─▶ Translated SRT / Bilingual ASS / Japanese SRT / Review & Quality Reports
```

## GPU & VRAM Profiles

The default pipeline uses **Anime Whisper + GalTransl 7B** on an NVIDIA GPU supported by the runtime build (**sm_75 or newer** for the standard Windows portable package).

> [!WARNING]
> **GTX 16 series compatibility on Windows**
>
> A GTX 1660 SUPER user reported that Anime Whisper jobs finished with empty subtitles in v0.1.4 and v0.1.5. The cause and impact on other GPUs are still under investigation. Test a short clip with clear Japanese dialogue before starting a batch. [Troubleshoot or report empty subtitles](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md#empty-subtitles-on-gtx-16-series-cards)

| VRAM profile | Supported combinations & strategy |
| --- | --- |
| **12 GiB and above** | All compatible ASR (Anime / Qwen) and translator (GalTransl / Sakura / Sugoi) models; batch 24, full GPU translation |
| **10 GiB** | Anime + GalTransl (or Japanese-only); batch 24, full GPU translation |
| **8 GiB** | Anime + GalTransl (or Japanese-only); batch 24, smaller translation buffer, full GPU translation |
| **6 GiB** | Anime + GalTransl (or Japanese-only); batch 8, 18 translation layers on GPU, remainder on CPU |
| **4 GiB (experimental)** | Anime + GalTransl (or Japanese-only); batch 4, FP16 alignment, 6 translation layers on GPU, remainder on CPU (slower) |

> See the [Windows guide for exact free-memory checks and benchmark notes](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/WINDOWS-EN.md#gpu-memory-and-queues).

## CLI Quick Start

On Linux, WSL, or a Windows [source installation](docs/INSTALL-EN.md), run from the repository root:

```bash
# Default: Anime Whisper + GalTransl 7B -> Simplified Chinese SRT + bilingual ASS
python scripts/video_to_zh_srt.py "path/to/input.mp4"

# Japanese-only SRT (skips translation model)
python scripts/video_to_zh_srt.py "path/to/input.mp4" --japanese-only

# Traditional Chinese + keep a separate Japanese SRT
python scripts/video_to_zh_srt.py "path/to/input.mp4" --target-language zh-Hant --output-japanese

# Compare Qwen3-ASR or Sakura 14B
python scripts/video_to_zh_srt.py "path/to/input.mp4" --asr qwen --translator sakura

# Batch-process a folder with verified resume
python scripts/video_to_zh_srt.py "path/to/videos" --recursive --resume
```

### Default Output Files

For `sample.mp4`, final subtitles are written to `outputs/` (and the bilingual ASS—or translated SRT when bilingual is off—is copied beside the video), while audio and intermediates live under `work/`:

| Output file | Description |
| --- | --- |
| `sample.zh-s.srt` / `sample.zh-t.srt` / `sample.en.srt` | Translated SRT for the selected target language |
| `sample.zh-s.ass` / `sample.zh-t.ass` / `sample.en.ass` | Bilingual ASS (translation above, Japanese below; optional speaker colouring) |
| `sample.ja.srt` | Japanese SRT (written with `--japanese-only` or `--output-japanese`) |
| `work/sample/*.review.json` / `*.quality.txt` | Translation review list and optional quality report |

Detailed flags, config files, and standalone scripts are documented in [docs/CLI.md](docs/CLI.md) and [docs/CONFIGURATION.md](docs/CONFIGURATION.md) (Chinese).

## Development & Documentation

- Full documentation index: [docs/README.md](docs/README.md)
- Development, testing, GUI validation, and architecture notes: [docs/development/README.md](docs/development/README.md) (Chinese)
- Automated checks: `ruff check scripts tests` and `python -m pytest -q`

## License & Acknowledgements

The original code in this repository is licensed under the **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)**.

Third-party code (including modules adapted from [WhisperJAV](https://github.com/meizhong986/WhisperJAV)), bundled libraries (PySide6, OpenCC, FFmpeg, etc.), and model weights remain subject to their own upstream terms. **The GPL-3.0 project license does not override the non-commercial restrictions on the GalTransl or Sakura models.** See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for details.
