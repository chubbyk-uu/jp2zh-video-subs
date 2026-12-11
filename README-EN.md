# Local Video Subtitle Pipeline

[中文说明](README.md) | English

This project generates Simplified Chinese, Traditional Chinese, or experimental English SRT subtitles
from local Japanese video files and writes a bilingual ASS by default. It can also generate a
Japanese SRT without translation. Inference runs fully offline after the required models are downloaded.

Windows users can start with the portable desktop GUI in the
[latest release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest).
It bundles the application runtime and FFmpeg, but not third-party model weights; follow
`INSTALL-EN.txt` or `INSTALL-CN.txt` on the release page. Models can be installed from the GUI,
or manually with the relocatable root-level `hf.cmd`. The command-line workflow remains fully
supported for source installations and advanced use.

![Windows development GUI in English with Japanese SRT only selected at the 6 GiB GPU memory profile](docs/images/gui-en.png)

The Windows development build shown here uses demo jobs and example folders (`outputs` and
`work`). Check the release notes for features available in each download. [Desktop GUI instructions](#desktop-gui)

It ships two transcription backends, selectable with `--asr`:

- **`anime` (default)** — `litagin/anime-whisper` for text, WhisperSeg for weak-speech framing, semantic scene boundaries, and Qwen forced alignment with automatic VAD fallback. This is the recommended main line for the current JAV/anime-style material.
- **`qwen`** — `Qwen3-ASR-1.7B` for content plus `Qwen3-ForcedAligner-0.6B` for timing, over WhisperSeg speech frames with aligner fallback recovery. Useful as a cleaner text/timing comparison line.

…and three translation backends, selected compatibly with `--target-language`:

- **`galtransl` (default)** — `Sakura-GalTransl-7B-v3.7`, a Japanese→Chinese model GRPO-tuned for visual-novel dialogue. Smaller and faster than Sakura-14B with more colloquial output; follows a terminology table natively in its native `src->dst #note` format.
- **`sakura`** — `Sakura-14B-Qwen2.5-v1.0`, a larger light-novel/galgame model. Heavier but a useful second opinion on long, complex lines.
- **`sugoi` (experimental)** — `Sugoi-14B-Ultra`, the Japanese→English backend. It translates numbered batches of ten with strict identifier validation, split/retry, and per-line fallback. English output still needs manual review, especially for names, speaker direction, and ASR-corrupted dialogue.

`galtransl` and `sakura` produce Simplified Chinese and support built-in plus external glossaries (`--glossary` / `--no-glossary`); Traditional Chinese applies bundled
OpenCC conversion afterward (generic `s2t` by default, or `s2tw` / `s2twp` / `s2hk` via `--opencc-config`). Experimental English requires `sugoi`. The GUI enforces these compatible
combinations automatically.

See [docs/BACKENDS.md](docs/BACKENDS.md) (Chinese) for feature-by-feature backend comparisons.

For tuning, backend comparisons, all options, step-by-step usage, and troubleshooting,
see the detailed docs under [docs/](docs/) (Chinese; listed in [Documentation](#documentation)).

## What It Does

The one-command pipeline performs these steps:

1. Extract a 16 kHz mono WAV file from the input video with `ffmpeg`.
2. Transcribe Japanese audio into a Japanese SRT with the selected ASR backend (`anime` by default).
3. Translate the Japanese SRT into the selected target language (`zh-Hans` by default); `zh-Hant` adds OpenCC conversion (`s2t` by default, or `s2tw` / `s2twp` / `s2hk` via `--opencc-config`).
4. Generate a bilingual ASS by default (translated text on top, Japanese below) and copy it next to the input video.
5. Optionally write a target-aware quality report for coverage, possible missed speech, duplicate-looking lines, and source-script residue when `--quality-report` is set.

Use `--japanese-only` to produce only a Japanese SRT, or `--output-japanese` to save one
alongside translated output.

The default anime backend runs WJ-style ASR framing with semantic scene boundaries,
WhisperSeg frames, anime-whisper text, and forced alignment with local or whole-frame VAD
fallback. Use `--asr qwen` to compare transcription text and timing. The pipeline releases
ASR models before loading the translator. It sorts SRT cues and resolves time overlaps.
[ASR backend details](docs/BACKENDS.md)

When the CLI processes a video directory directly, it runs the smallest videos first and
extracts the next video's audio in a single background worker. The GUI follows the task
list order and can finish each video or process the queue by stage.

No online API is required for inference. Model files are not included in this repository and should not be committed.

## Project Layout

```text
.
├── models/                         # Local models, not committed
│   ├── anime-whisper/               # Default anime ASR text model
│   ├── whisperseg/model.onnx        # Default anime weak-speech VAD model
│   ├── Qwen3-ASR-1.7B/              # Optional Qwen ASR model (content)
│   ├── Qwen3-ForcedAligner-0.6B/    # Default Anime/Qwen timing model
│   ├── Sakura-GalTransl-7B-v3.7-GGUF/ # Default translation model
│   ├── Sakura-14B-Qwen2.5-v1.0-GGUF/ # Alternate (larger) translation model
│   ├── Sugoi-14B-Ultra-GGUF/           # Optional Japanese-to-English model
│   └── voice-gender-classifier/     # Optional ECAPA gender model (bilingual colouring)
├── outputs/                         # Final translated SRT and bilingual ASS files
├── scripts/
│   ├── video_to_zh_srt.py           # One-command video-to-Chinese-SRT pipeline
│   ├── transcribe_ja_srt_qwen.py    # WAV/audio to Japanese SRT (Qwen/anime shared backend)
│   ├── quality_report.py            # Subtitle quality report
│   ├── translate_srt_galtransl.py   # Japanese SRT to Chinese SRT (default Sakura-GalTransl)
│   ├── translate_srt_sakura.py      # Japanese SRT to Chinese SRT (Sakura-14B)
│   ├── translate_srt_sugoi.py       # Japanese SRT to English SRT (Sugoi)
│   ├── convert_srt_opencc.py        # Simplified-to-Traditional SRT conversion
│   ├── download_models.py            # GUI/CLI model download queue
│   ├── model_catalog.py              # Shared model locations and requirements
│   ├── retime_existing_subtitles.py # Retiming + ASS refresh from existing outputs
│   ├── make_bilingual_ass.py        # Bilingual ASS (Chinese on top, Japanese below) + speaker colouring
│   ├── ecapa_gender.py              # Vendored ECAPA-TDNN voice gender classifier
│   └── srt_utils.py                 # Shared SRT parsing, timing, and interval helpers
├── docs/                            # Detailed docs (backend comparison, usage)
├── tests/                           # Pytest unit tests for the pure helpers and batch pipeline
└── work/                            # Intermediate files (audio, intermediate SRTs)
```

## Requirements

Verified environment:

- OS: Ubuntu 24.04 / Linux x86_64
- Python: 3.11 or 3.12 (the current test host uses Python 3.12)
- FFmpeg: 6.1.1
- `qwen-asr`: 0.0.6 (Qwen ASR and forced-aligner runtime; pulls in `torch`, `transformers`, `librosa`, `soundfile`)
- `onnxruntime-gpu`: 1.27.0 (WhisperSeg VAD for the default anime backend; imported directly, not pulled in by `qwen-asr` — on a CPU-only host install `onnxruntime` instead)
- `torch`: 2.12 on an RTX 50-series (Blackwell) GPU
- `llama-cpp-python`: 0.3.33 (CUDA build for GPU translation)
- `numpy`: 2.4.6 (`<2.5` is required by the installed `numba` used for semantic scenes)
- `huggingface-hub`: 0.36.2
- `opencc`: 1.4.1 (bundled by the Windows portable runtime)

Recommended hardware:

- GPU: An NVIDIA GPU with 12 GiB or more gives access to all compatible models. The 10, 8,
  and 6 GiB profiles support Anime + GalTransl and Japanese-only Anime transcription.
  The 8 GiB profile reduces translation buffers. The 6 GiB profile reduces the ASR batch
  size and moves part of translation to the CPU. The app checks available VRAM before
  starting and before loading models. [Profile settings and memory requirements](docs/USAGE.md#桌面-gui)
- CPU: 8 cores or more.
- RAM: 16 GB minimum, 32 GB recommended.
- Disk: at least 20 GB free for the default models and outputs.

The default anime backend and the Qwen comparison backend require a CUDA GPU.

> GPU/driver note: `qwen-asr` runs on PyTorch, so the installed `torch` must match your
> GPU. On very new GPUs (e.g. NVIDIA Blackwell / RTX 50-series) the default PyPI wheel may
> not have kernels for your compute capability — install a matching CUDA build first, e.g.
> `pip install --index-url https://download.pytorch.org/whl/cu128 torch torchaudio`.

## Installation

Create and activate a Python 3.11 or 3.12 virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -r requirements.txt
```

Install FFmpeg:

```bash
sudo apt update
sudo apt install -y ffmpeg
```

`llama-cpp-python` installed from PyPI is usually CPU-only. If you want GPU acceleration for translation, reinstall it with CUDA support after installing the CUDA toolkit and build tools:

```bash
CMAKE_ARGS='-DGGML_CUDA=on' FORCE_CMAKE=1 \
  python -m pip install --force-reinstall --no-cache-dir llama-cpp-python==0.3.33
```

## Download Models

The GUI has a modal **Manage models…** window beside the model-status
message. It can select the models required by the current ASR/translator settings or all
missing models, then download them sequentially from Hugging Face or the third-party
HF-Mirror source. Downloads prefer the Hugging Face/Xet client and retain partial files for
resume; users can turn off the preferred client to force resumable compatibility HTTP, and an
optional unauthenticated HTTP/HTTPS proxy can be set directly in the window. The manager can
also open or clear the shared Xet download cache without removing installed models. HF-Mirror
is intended for public models and the downloader does not forward a cached private Hugging
Face token to it.
Installed models can be selected for re-download or deleted after a second confirmation.
The backend selector is part of the GUI and this project's `scripts/download_models.py` helper;
it is not an option accepted by the root-level Hugging Face `hf.cmd` wrapper. See
[docs/USAGE.md](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/USAGE.md)
for the project-helper CLI example.

The root-level `hf.cmd` instructions below remain available for manual setup. Source
installations can use the commands directly. The manual commands pin the same upstream
revisions as the current model catalog so they do not silently follow later changes on a
repository's default branch.

Default one-command models:

- Anime ASR text: [`litagin/anime-whisper`](https://huggingface.co/litagin/anime-whisper)
- Anime weak-speech VAD: [`TransWithAI/Whisper-Vad-EncDec-ASMR-onnx`](https://huggingface.co/TransWithAI/Whisper-Vad-EncDec-ASMR-onnx)
- Anime/Qwen timing: [`Qwen/Qwen3-ForcedAligner-0.6B`](https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B)
- Translation: [`SakuraLLM/Sakura-GalTransl-7B-v3.7`](https://huggingface.co/SakuraLLM/Sakura-GalTransl-7B-v3.7)

Optional comparison models:

- Qwen ASR comparison: [`Qwen/Qwen3-ASR-1.7B`](https://huggingface.co/Qwen/Qwen3-ASR-1.7B)
- Experimental English translation: [`sugoitoolkit/Sugoi-14B-Ultra-GGUF`](https://huggingface.co/sugoitoolkit/Sugoi-14B-Ultra-GGUF)

The `hf` command is installed by `huggingface-hub` from `requirements.txt`. Download
models to the default paths:

```bash
mkdir -p models

# Default anime ASR backend
hf download litagin/anime-whisper \
  --revision 22e2008a8182b357da3922a6308d095008f72973 \
  --local-dir models/anime-whisper

mkdir -p models/whisperseg
hf download TransWithAI/Whisper-Vad-EncDec-ASMR-onnx \
  model.onnx \
  --revision 6ac29e2cbf2f4f8e9b639861766a8639dd666e9c \
  --local-dir models/whisperseg

# Default Anime timing and Qwen timing
hf download Qwen/Qwen3-ForcedAligner-0.6B \
  --revision c7cbfc2048c462b0d63a45797104fc9db3ad62b7 \
  --local-dir models/Qwen3-ForcedAligner-0.6B

# Optional Qwen ASR comparison line
hf download Qwen/Qwen3-ASR-1.7B \
  --revision 7278e1e70fe206f11671096ffdd38061171dd6e5 \
  --local-dir models/Qwen3-ASR-1.7B

# Default translation model (Sakura-GalTransl-7B-v3.7, ~6.25 GB high-quality quant)
hf download SakuraLLM/Sakura-GalTransl-7B-v3.7 \
  Sakura-Galtransl-7B-v3.7.gguf \
  --revision 759d76b1745f4428308de6564c5ab710d4358b2e \
  --local-dir models/Sakura-GalTransl-7B-v3.7-GGUF
```

Default required files:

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

Qwen comparison additionally needs:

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

The larger `sakura` translator (`--translator sakura`) needs
[`SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF`](https://huggingface.co/SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF) instead:

```bash
hf download SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF \
  sakura-14b-qwen2.5-v1.0-iq4xs.gguf \
  --revision f370f85114971e556ba9ab7cdfd00fe9fe88dd53 \
  --local-dir models/Sakura-14B-Qwen2.5-v1.0-GGUF
```

Experimental English output (`--target-language en`) needs Sugoi 14B Ultra:

```bash
hf download sugoitoolkit/Sugoi-14B-Ultra-GGUF \
  Sugoi-14B-Ultra-Q4_K_M.gguf \
  --revision d8dd836bf519a604530779cbf5ce13ffb35c3eeb \
  --local-dir models/Sugoi-14B-Ultra-GGUF
```

Bilingual speaker colouring (opt-in with `--colour-by-speaker`) needs the ECAPA voice
gender model [`JaesungHuh/voice-gender-classifier`](https://huggingface.co/JaesungHuh/voice-gender-classifier)
(~60 MB, torch-only). It is optional — without it the bilingual ASS is still written,
just uncoloured:

```bash
hf download JaesungHuh/voice-gender-classifier \
  --revision db1222153bd60337e900be22add7af180452adc0 \
  --local-dir models/voice-gender-classifier
```

```text
models/voice-gender-classifier/model.safetensors
models/voice-gender-classifier/config.json
```

## One-Command Usage

Process one video:

```bash
python scripts/video_to_zh_srt.py path/to/input.mp4
```

That command is the default line: `anime` ASR (anime-whisper + WhisperSeg + semantic scene
+ forced alignment with VAD fallback), `galtransl` translation, Chinese SRT, and bilingual ASS. Add
`--quality-report` for tuning/test runs. Common variants:

```bash
# Default ASR + default translation (Anime + GalTransl)
python scripts/video_to_zh_srt.py path/to/input.mp4

# Default anime ASR, but disable semantic scene pre-segmentation for A/B testing
python scripts/video_to_zh_srt.py path/to/input.mp4 --anime-scene-backend none

# Qwen comparison line
python scripts/video_to_zh_srt.py path/to/input.mp4 --asr qwen

# Keep default anime ASR, but switch the translator
python scripts/video_to_zh_srt.py path/to/input.mp4 --translator sakura

# Traditional Chinese (generic OpenCC s2t by default; choose s2tw / s2twp / s2hk via --opencc-config)
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language zh-Hant --opencc-config s2twp

# External glossary (src->dst #note, TSV, or JSON; merges over built-in terms by default, add --no-glossary to replace them)
python scripts/video_to_zh_srt.py path/to/input.mp4 --glossary path/to/terms.txt

# Experimental English (Sugoi is the compatible backend; manual review recommended)
python scripts/video_to_zh_srt.py path/to/input.mp4 --target-language en --translator sugoi
```

Process all supported video files in a directory:

```bash
python scripts/video_to_zh_srt.py path/to/videos/
```

Process subdirectories as well:

```bash
python scripts/video_to_zh_srt.py path/to/videos/ --recursive
```

Batch order (smallest first) and background audio prefetch are described in
[What It Does](#what-it-does); no extra flags are needed.

If your videos are on a Windows drive mounted by WSL, use the generic mounted Linux path:

```bash
python scripts/video_to_zh_srt.py "/mnt/<drive>/<path-to-videos>"
```

Do not put private local paths in public documentation or issue reports.

For config files, the full default-behavior reference, all common options, step-by-step
per-script usage, the CUDA check, and troubleshooting, see [docs/USAGE.md](docs/USAGE.md) (Chinese).

## Desktop GUI

### Windows portable release

1. Download every `jp2zh-video-subs-windows-x64-cuda-program.7z.*` volume from the
   [latest release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest).
2. Put all volumes in one directory and extract from `.7z.001` with 7-Zip or NanaZip.
3. Double-click `jp2zh-subtitle-tool.exe` in the extracted folder.
4. Choose the ASR model and subtitle language. Open **Manage models…**, click **Select current configuration**, choose a download source, and click **Download selected**.
   For manual setup with `hf.cmd`, see `INSTALL-EN.txt` on the release page.

When upgrading, extract to a new folder and copy your existing `models` folder into it. Back up any outputs or work files you want to keep.
The package bundles Python, FFmpeg, and the CUDA runtime. A working NVIDIA driver is required.
On first launch, the app lists missing models. After changing model files manually, click **Refresh** to check device status again.

### Task queue and reports

- Drop in videos or folders, choose the ASR model and subtitle language, then click **Start**.
  Choose **Japanese SRT only** to skip translation and install only the ASR models. Choose
  **Also save Japanese SRT** to save Japanese subtitles alongside translated output.
- **Finish each video** is the default and delivers each result as it finishes.
  **Process queue by stage** extracts audio for the whole queue, then transcribes and
  translates, reusing models within each stage. Audio extraction uses one worker by
  default, with a two-worker option in staged mode. If a job pauses for GPU memory,
  free some VRAM or select a suitable profile, then click **Continue unfinished tasks**
  to reuse verified work. [Queue benchmarks and recovery details](docs/STAGED_QUEUE_PLAN.md)
- Unfinished jobs return when you reopen the app. If a source drive is temporarily offline, those jobs stay in the queue and available jobs can continue.
  Reconnect the drive and click **Start** again. For failed or cancelled jobs, click **Retry failed** first.
- Double-click a completed job, or right-click and select **View review / terms report…**, to open the available reports. The job status shows how many cues need review.
- Use **Advanced settings…** to choose a Traditional Chinese OpenCC profile or load an external glossary.

v0.1.3 passed native Windows startup checks and full runs of Anime + GalTransl and Qwen + GalTransl on an RTX 5080. See the [GUI test plan](docs/GUI_TEST_PLAN.md) for earlier validation records.

### Run the GUI from source

The same PySide6 GUI is available from a source checkout:

```bash
python -m pip install -r requirements-gui.txt
python scripts/run_gui.py
```

The GUI drives the existing CLI pipeline rather than maintaining a separate inference path.
`packaging/windows/` contains the pinned runtime inputs and reproducible Windows staging scripts.

## Outputs

For `path/to/input.mp4`, the default outputs are:

- `work/input/input.wav`: extracted 16 kHz mono WAV audio.
- `work/input/input.ja.srt`: main-pass Japanese subtitles used for translation by default.
- `work/input/pipeline.log`: full pipeline log with per-stage timestamps (stdout + stderr of every subprocess). Appended across runs, survives terminal disconnects and reboots.
- `work/input/input.quality.txt`: quality report, only when `--quality-report` is set.
- `work/metrics.jsonl`: one JSON line of key quality metrics per processed video, only when `--quality-report` is set (entries, VAD coverage, kana residue, adjacent duplicates). Shared across videos and runs, for comparing tuning changes over time.
- `outputs/input.zh-s.srt`: final Simplified-Chinese SRT. Traditional Chinese uses
  `.zh-t.srt`; English uses `.en.srt`.
- `.review.json` records cues flagged for manual review and their original text. GalTransl and
  Sakura also produce a `.terms.txt` report when a glossary is enabled.
- `path/to/input.zh-s.ass`: bilingual ASS copied next to the input video, with the same
  target suffix (`.zh-t.ass` or `.en.ass` for the other targets). Bilingual
  output is on by default, so the ASS (not the SRT) is the artifact placed beside the
  video; the translated SRT still stays in `outputs/`. With `--no-bilingual`, the translated
  SRT is copied next to the video instead.

Japanese SRT files keep the recognized speech timing and are used for gap
analysis, VAD coverage, and quality reports. The translated SRT is the display
subtitle: the one-command pipeline slightly extends its cue end times so short
lines do not disappear immediately when speech ends. Bilingual ASS files take
their timing from the translated SRT; Japanese text in ASS is aligned by subtitle
index only.
By default, a Chinese cue over 20 visible characters (including punctuation) is
split at the punctuation nearest its midpoint (`。？！.!?，、,`). Any closing quotation mark
immediately after the punctuation stays on the first line. Both lines share the same cue timing.
Without suitable punctuation, the original line is kept. Use
`--display-wrap-max-chars 0` to disable this or pass another threshold.
English wraps at word boundaries into at most two lines, using 60 characters as the default
single-line trigger. The earlier two-source, 200-cue evaluation established that the more
conservative 42-character setting was safely within the 1280×720 ASS width; the new 60-character
default reduces overly aggressive wrapping. Because English translation is experimental, review
both translation quality and final rendering for the target player and resolution.

## Documentation

The detailed reference docs are maintained in Chinese only:

- [docs/BACKENDS.md](docs/BACKENDS.md) — ASR and Chinese/English translation backend comparisons, how each line works, and when to prefer which.
- [docs/USAGE.md](docs/USAGE.md) — config files, full default behavior, all common options, step-by-step per-script usage, the CUDA check, and troubleshooting.
- [docs/GUI_TEST_PLAN.md](docs/GUI_TEST_PLAN.md) — executable GUI test matrix, Windows portable acceptance cases, and run/defect record templates (Chinese).
- [docs/STAGED_QUEUE_PLAN.md](docs/STAGED_QUEUE_PLAN.md) — staged queue design, Windows benchmarks, and failure recovery (Chinese).
- [docs/MODEL_EVALUATION_PLAN.md](docs/MODEL_EVALUATION_PLAN.md) — closed evaluation and model-comparison plan; historical scope retained, Windows validation not performed (Chinese).
- [docs/MODEL_EVALUATION_PROGRESS_20260928.md](docs/MODEL_EVALUATION_PROGRESS_20260928.md) — first 10-clip pilot, candidate comparisons, and evidence limits; not a full-video accuracy ranking (Chinese).
- [docs/MODEL_EVALUATION_EXPANSION_20260928.md](docs/MODEL_EVALUATION_EXPANSION_20260928.md) — initial difficult-dialogue expansion: locked groups, selection evidence, exclusions, and test limits (Chinese).
- [docs/MODEL_EVALUATION_DECISION_20260928.md](docs/MODEL_EVALUATION_DECISION_20260928.md) — 20-window comparison and two viewing blind tests: all three candidates rejected, defaults unchanged; experimental data deleted and further selection paused (Chinese).

## Testing

The pure helper functions (SRT parsing, timing, interval math, noise/duplicate detection, translation cleanup) are covered by `pytest` and do not need the models or a GPU:

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
ruff check scripts tests
```

Shared pytest and Ruff settings live in `pyproject.toml`; `.editorconfig`
standardizes UTF-8, LF line endings, indentation, and final newlines. Install
`requirements.txt` first, or `requirements-gui.txt` when working on the desktop
interface. GitHub Actions runs CPU tests, Ruff, shell syntax checks, and Qt translation
catalog validation on pushes and pull requests to `main`. CUDA inference and the Windows
portable package are tested separately before release. See the [CI workflow](.github/workflows/ci.yml).

## Git Policy

Commit source files and documentation:

- `README.md`, `README-EN.md`, `LICENSE`, tracked public documents under `docs/`, and requirement/config files
- `scripts/`
- `tests/`
- `.gitignore` and placeholder files

Do not commit:

- `models/`
- private input videos
- `work/`
- generated `outputs/`
- the local project plan `docs/PLAN.md`
- virtual environments and `__pycache__/`

## License

The original code in this repository is licensed under the
[MIT License](LICENSE). Third-party code, libraries, FFmpeg builds, and model
weights remain subject to their own licenses; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). In particular, the MIT
license does not override the non-commercial terms of the GalTransl and Sakura
translation models.

## Future Work

- Continue A/B review of the default anime line against the current Qwen comparison line, especially weak-speech recall, local mishears, and readability splits.
- Improve Qwen text accuracy without re-enabling long merged context by default unless manual review shows hallucination and tail drift stay controlled.
- Qwen gap recapture has been removed; continue improving Qwen recall through WhisperSeg/scene framing and text recognition quality instead of a second ASR pass.
- HY-MT and the legacy Whisper ASR backend have been removed; the pipeline now exposes two ASR backends (`anime`/`qwen`) and three translators (`galtransl`/`sakura`/`sugoi`) under a target-language compatibility matrix.
- Continue improving ASR post-processing for isolated symbols, meaningless short subtitles, OCR-like noise, and end-credit noise.
