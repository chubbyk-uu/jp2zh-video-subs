# 源码安装与模型下载

[English](INSTALL-EN.md) · [文档目录](README.md) · [Windows 绿色版](WINDOWS.md) · [模型选择](BACKENDS.md)

以下命令用于 Linux／WSL，在仓库根目录执行。源码版已在 Ubuntu 24.04、Python 3.12 和 NVIDIA CUDA 上验证。项目可使用 Python 3.11 或 3.12。模型和处理文件建议至少预留 20 GB，系统内存建议至少 16 GB。

## 安装运行环境

```bash
sudo apt update
sudo apt install -y ffmpeg
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Anime 和 Qwen 识别都需要 CUDA。若 PyTorch 无法在显卡上运行，换用与 GPU 和驱动匹配的 PyTorch CUDA 构建。翻译需要 GPU 加速时，安装 CUDA Toolkit 和编译工具链，再重装项目要求版本的 CUDA 构建。安装版本以依赖文件为准。[依赖版本](../requirements.txt) · [CUDA 检查](TROUBLESHOOTING.md#cuda-检查)

```bash
CMAKE_ARGS='-DGGML_CUDA=on' FORCE_CMAKE=1 \
  python -m pip install --force-reinstall --no-cache-dir llama-cpp-python==0.3.33
```

## 下载模型

用项目下载器一次安装默认 Anime + GalTransl 所需模型。下载器使用固定的模型版本和目录。[模型下载清单](../scripts/model_catalog.py)

```bash
python scripts/download_models.py \
  --model anime-whisper --model whisperseg --model qwen-forced-aligner --model galtransl-7b
```

只用 Anime 听写日文时，省去 `--model galtransl-7b`。用 Qwen 听写时，把 `anime-whisper` 换成 `qwen-asr-1.7b`，保留 WhisperSeg 和对齐器。其它模型可按需安装。

| 用途 | 下载器 `--model` 参数 |
| --- | --- |
| Sakura 14B 日译中 | `sakura-14b` |
| Sugoi 14B 实验性日译英 | `sugoi-14b` |
| 双语 ASS 说话人性别着色 | `speaker-gender` |

默认从 Hugging Face 官方站下载，客户端优先使用 Hugging Face／Xet。也可指定 `--source mirror` 走第三方 HF-Mirror，指定 `--download-backend compat` 走兼容 HTTP，或用 `--proxy http://127.0.0.1:7890` 设置不带认证的 HTTP／HTTPS 代理。这些参数适用于项目下载器。Windows 包内 `hf.cmd` 的手动下载用法见对应版本的安装说明。[当前 Windows 手动下载命令](../packaging/windows/INSTALL-CN.txt)

## 启动并验证

```bash
python scripts/video_to_zh_srt.py "path/to/input.mp4"
```

如需桌面界面，在同一环境安装 GUI 依赖后启动。WSL 需要可用的 WSLg。

```bash
python -m pip install -r requirements-gui.txt
python scripts/run_gui.py
```

[命令行用法](CLI.md) · [GUI 操作](WINDOWS.md#第一次生成字幕) · [排障](TROUBLESHOOTING.md)
