# Source Setup and Model Downloads

[中文](INSTALL.md) · [Documentation index](README.md) · [Windows portable guide](WINDOWS-EN.md)

Run the commands from the repository root on Linux or WSL. Ubuntu 24.04 with Python 3.12 and NVIDIA CUDA has been tested. The project supports Python 3.11 or 3.12. Allow at least 20 GB of disk space for the default models and working files, and at least 16 GB of system memory.

## Install dependencies

```bash
sudo apt update
sudo apt install -y ffmpeg
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Anime and Qwen ASR require a CUDA GPU. If PyTorch cannot use your GPU, install a CUDA build compatible with your GPU and driver. For GPU translation, install the CUDA Toolkit and build tools, then build the pinned version of `llama-cpp-python` with CUDA enabled. [Pinned dependencies](../requirements.txt) · [CUDA checks (Chinese)](TROUBLESHOOTING.md#cuda-检查)

```bash
CMAKE_ARGS='-DGGML_CUDA=on' FORCE_CMAKE=1 \
  python -m pip install --force-reinstall --no-cache-dir llama-cpp-python==0.3.33
```

## Download the models

```bash
python scripts/download_models.py \
  --model anime-whisper --model whisperseg --model qwen-forced-aligner --model galtransl-7b
```

Omit `--model galtransl-7b` for Japanese-only Anime transcription. For Qwen ASR, replace `anime-whisper` with `qwen-asr-1.7b` and keep WhisperSeg and the aligner. The optional model keys are `sakura-14b` for Chinese translation, `sugoi-14b` for experimental English translation, and `speaker-gender` for ASS speaker colouring. [Model revisions and file list](../scripts/model_catalog.py)

The downloader defaults to Hugging Face and prefers its Xet client. Use `--source mirror` for the third-party HF-Mirror, `--download-backend compat` for resumable HTTP, or `--proxy http://127.0.0.1:7890` for an unauthenticated HTTP or HTTPS proxy.

## Run the tool

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4"
```

To run the desktop app, install the GUI dependencies in the same environment. WSL needs a working WSLg installation.

```bash
python -m pip install -r requirements-gui.txt
python scripts/run_gui.py
```

[CLI guide (Chinese)](CLI.md) · [Desktop controls](WINDOWS-EN.md#create-your-first-subtitles)
