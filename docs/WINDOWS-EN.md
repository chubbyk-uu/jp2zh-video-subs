# Windows Portable User Guide

[中文](WINDOWS.md) · [Documentation index](README.md) · [Download the latest portable release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)

## Download and launch

1. Use Windows 10 or 11 x64 and an NVIDIA GPU with a working driver. The portable package includes Python, FFmpeg, and the CUDA runtime. Allow at least 20 GB of disk space for the default models and working files, and more for long videos or extra models.
2. Under **Assets** on the release page, download every `jp2zh-video-subs-windows-x64-cuda-program.7z.*` volume. Place them in the same folder and open `.7z.001` with 7-Zip or NanaZip.
3. Double-click `jp2zh-subtitle-tool.exe` in the extracted folder. Choose a writable location with enough free space, such as `D:\Tools\jp2zh-video-subs\`.
4. When upgrading, extract to a new folder and copy your existing `models` folder into it. Keep the old installation until the new one works. To reuse old work and outputs, point the GUI to their existing folders.

The latest published release is v0.1.3. GPU memory profiles, staged queues, separate Japanese SRT output, and continuation after GPU memory interruptions are features of the current development build. v0.1.3 has an ASR batch-size control. [v0.1.3 release notes](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/tag/v0.1.3) · [Download its INSTALL-EN.txt](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/download/v0.1.3/INSTALL-EN.txt)

## Create your first subtitles

1. **Choose models and language.** Start with **Anime (recommended)**, **Simplified Chinese**, and **GalTransl 7B (recommended)**.
2. **Download the models.** Open **Manage models…**, click **Select current configuration**, choose Hugging Face or the third-party HF-Mirror, and click **Download selected**. Return to the main window once downloads finish.
3. **Add a video.** Drag in an MP4 or MKV, or use **Add videos**. Start with one short video. Enable **Scan subfolders** if you want to include videos in nested folders.
4. **Check the output and work folders.** The defaults are `outputs` and `work`. Keep the intermediate files on the first run so you can inspect the audio and logs or resume processing. **Copy subtitles beside video** writes a copy for your player to load.
5. **Click Start.** See the job list for status or enable **Show logs** for details. When the job finishes, click **Open output folder** or load the SRT or ASS in your video player.

If a download stalls, try the other download source or turn off **Prefer Hugging Face/Xet** to use compatibility HTTP. The manager supports unauthenticated HTTP or HTTPS proxies and retains incomplete downloads for resuming. For manual downloads, consult the `INSTALL-EN.txt` included with your release. [Current manual download commands](../packaging/windows/INSTALL-EN.txt)

## Choose subtitle files and find the results

For a video called `sample.mp4`, the translated filename uses `.zh-s`, `.zh-t`, or `.en` for Simplified Chinese, Traditional Chinese, or English.

| Goal | GUI setting | Files in the output folder |
| --- | --- | --- |
| Translated and bilingual subtitles | Choose a translation language and leave **Generate bilingual ASS** enabled | Translated SRT and bilingual ASS. The translation appears above the Japanese line |
| Translated SRT only | Clear **Generate bilingual ASS** | Translated SRT |
| Save Japanese alongside a translation (development build) | Select **Also save Japanese SRT** | The selected translated output plus `sample.ja.srt` |
| Transcribe Japanese only (development build) | Choose **Japanese SRT only** as the subtitle language | `sample.ja.srt`. Install the ASR models and run without translation |

**Copy subtitles beside video** copies the ASS in bilingual mode or the translated SRT when bilingual output is off. A separate Japanese SRT is copied too if selected. Videos with the same name can collide when they share an output or work folder. Rename the videos or run them in separate batches with different folders.

**After success** can keep all intermediates, remove the extracted audio, or keep only final subtitles, quality reports, and logs. A separate Japanese SRT counts as a final subtitle. Relevant intermediate files are kept for failed or cancelled jobs and translations flagged for review.

Double-click a completed job or use its context menu to open available review or terminology reports. Experimental English uses Sugoi. Review those translations manually. Use **Advanced settings…** to adjust Traditional Chinese conversion, the glossary, fonts, and colours. Colouring by speaker gender requires an additional model from the model manager.

## GPU memory and queues (development build)

| GPU memory profile | Supported models and settings |
| --- | --- |
| 12 GiB and above | All compatible ASR and translation models. ASR batch size 24 and full GPU translation |
| 10 GiB | Anime + GalTransl. ASR batch size 24 and full GPU translation |
| 8 GiB | Anime + GalTransl. ASR batch size 24 with smaller translation buffers and full GPU translation |
| 6 GiB | Anime + GalTransl. ASR batch size 8. GalTransl puts 18 layers on the GPU and uses the CPU for the rest |

The 10, 8, and 6 GiB profiles also support Japanese-only Anime transcription. GalTransl needs at least 7 GiB free before translation in the 10 and 8 GiB profiles, or 5 GiB free in the 6 GiB profile. Japanese-only Anime transcription needs at least 4 GiB free. The desktop and other apps consume GPU memory. The app disables profiles above the detected capacity and rechecks free memory on start. Follow the red message to change the profile or models if your selection is incompatible.

- **Finish each video** is the default. Each video's subtitles become available when that job finishes.
- **Process queue by stage** extracts the audio for all runnable jobs, then transcribes, translates, and produces the final files. It reuses models within each stage, so the first result may arrive later. Audio extraction defaults to one worker, with a two-worker option. One worker is recommended for mechanical drives. [Windows measurements and recovery details](development/STAGED_QUEUE_PLAN.md)

## Recover after an interruption

| Situation | What to do |
| --- | --- |
| The app reports missing models | Open **Manage models…** and select the current configuration again. Click **Refresh** after manually changing model files |
| A job pauses for GPU memory (development build) | Free VRAM or choose a lower profile, then click **Continue unfinished tasks**. The app checks which completed stages can be reused |
| You cancelled a job or one video failed | Read the log, fix the issue, and click **Retry failed**. Enable **Resume completed stages** to reuse verified results, then click **Start** |
| The source is unavailable after restarting | Reconnect the drive, confirm the original path is available, and click **Start** |
| You want to rerun a completed job (development build) | Right-click it and choose **Reprocess with current settings**, then click **Start**. Clear **Resume completed stages** to start over |
| The EXE will not open | Check that all archive volumes were extracted. Run `launch-debug.cmd` in the program folder to see the error |
| The player does not show subtitles | Check for a subtitle beside the video or load it manually. Select the ASS for bilingual subtitles |

The app checks inputs, settings, models, and files before reusing a stage. Changing relevant settings can invalidate that stage. An interruption halfway through translation usually requires starting that video's translation again. [More troubleshooting (Chinese)](TROUBLESHOOTING.md)
