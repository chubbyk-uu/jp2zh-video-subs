# Windows Portable User Guide

[中文](WINDOWS.md) · [Documentation index](README.md) · [Download the latest portable release](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/latest)

## Download and launch

1. Use Windows 10 or 11 x64 and an NVIDIA GPU with a working driver. The portable package includes Python, FFmpeg, and the CUDA runtime. Allow at least 20 GB of disk space for the default models and working files, and more for long videos or extra models.
2. Under **Assets** on the release page, download every `jp2zh-video-subs-windows-x64-cuda-program.7z.*` volume. Place them in the same folder and open `.7z.001` with 7-Zip or NanaZip.
3. Double-click `jp2zh-subtitle-tool.exe` in the extracted folder. Choose a writable location with enough free space, such as `D:\Tools\jp2zh-video-subs\`.
4. When upgrading, extract to a new folder and copy your existing `models` folder into it. Keep the old installation until the new one works. To reuse old work and outputs, point the GUI to their existing folders.

This guide applies to portable releases from v0.1.4 onward. If you use v0.1.3, see the setup file for that release. Its ASR batch-size control is in the main window. [v0.1.3 release notes](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/tag/v0.1.3) · [Download its INSTALL-EN.txt](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/download/v0.1.3/INSTALL-EN.txt)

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
| Save Japanese alongside a translation | Select **Also save Japanese SRT** | The selected translated output plus `sample.ja.srt` |
| Transcribe Japanese only | Choose **Japanese SRT only** as the subtitle language | `sample.ja.srt`. Install the ASR models and run without translation |

**Copy subtitles beside video** copies the ASS in bilingual mode or the translated SRT when bilingual output is off. A separate Japanese SRT is copied too if selected. Videos with the same name can collide when they share an output or work folder. Rename the videos or run them in separate batches with different folders.

**After success** can keep all intermediates, remove the extracted audio, or keep only final subtitles, quality reports, and logs. A separate Japanese SRT counts as a final subtitle. Intermediate files are kept if the job fails or is cancelled before cleanup, or translations need review.

Double-click a completed job or use its context menu to open available review or terminology reports. Experimental English uses Sugoi. Review those translations manually. Use **Advanced settings…** to adjust Traditional Chinese conversion, the glossary, fonts, and colours. Colouring by speaker gender requires an additional model from the model manager.

## GPU memory and queues

If you use a GTX 16 series card, check the Japanese transcript of a short clip before running a batch. See [Empty subtitles on GTX 16 series cards](#empty-subtitles-on-gtx-16-series-cards).

| GPU memory profile | Supported models and settings |
| --- | --- |
| 12 GiB and above | All compatible ASR and translation models. ASR batch size 24 and full GPU translation |
| 10 GiB | Anime + GalTransl. ASR batch size 24 and full GPU translation |
| 8 GiB | Anime + GalTransl. ASR batch size 24 with smaller translation buffers and full GPU translation |
| 6 GiB | Anime + GalTransl. ASR batch size 8. GalTransl puts 18 layers on the GPU and uses the CPU for the rest |
| 4 GiB (experimental) | Anime + GalTransl. ASR batch size 4 and FP16 alignment. Only 6 translation layers run on the GPU. The CPU handles the rest, which slows translation |

**The experimental 4 GiB profile is available in v0.1.5.** The standard portable build requires an NVIDIA GPU with compute capability 7.5 (sm_75) or higher. Keep at least 3 GiB free when starting a job and loading the first recognition model. A staged queue needs 2.5 GiB free when switching to the text or alignment model on the same GPU. Translation also needs 2.5 GiB free. Close GPU-intensive apps if the check fails.

On Windows, an RTX 5080 (16 GiB) processed two roughly two-hour videos by stage with the 4 GiB profile, bilingual subtitles, speaker colouring and quality reports. Sampled dedicated memory for the whole GPU rose from about 1.05 GiB to a peak of 3.34 GiB. Usage varies with the input, drivers and other apps. Testing on a physical 4 GiB card is still pending.

All profiles support Japanese-only Anime transcription. The other profiles require 4 GiB free for Anime. GalTransl requires 5 GiB free on the 6 GiB profile and 7 GiB free on profiles of 8 GiB or higher. The app disables profiles above the detected capacity and rechecks free memory on start. Follow the red message to change the profile or models if your selection is incompatible.

- **Finish each video** is the default. Each video's subtitles become available when that job finishes.
- **Process queue by stage** extracts the audio for all runnable jobs, then transcribes, translates, and produces the final files. It reuses models within each stage, so the first result may arrive later. Audio extraction defaults to one worker, with a two-worker option. One worker is recommended for mechanical drives. [Windows measurements and recovery details](development/STAGED_QUEUE_PLAN.md)

## Empty subtitles on GTX 16 series cards

A GTX 1660 SUPER (6 GB) user reported that Anime Whisper jobs finished in Windows portable releases v0.1.4 and v0.1.5, but the ASS file had a format line and no `Dialogue:` lines under `[Events]`. A numerical error during FP16 inference is one possible cause. This has yet to be verified on the card, and the impact on other models is unknown.

1. Choose a short clip with clear Japanese dialogue. Use new work and output folders and turn off **Copy subtitles beside video** and **Resume completed stages** to protect existing subtitles and avoid reusing earlier results.
2. Select Anime and **Japanese SRT only**. Under **After success**, choose **Keep all intermediate files**. Check the output `.ja.srt` for Japanese text. If the text looks correct and only the translation or ASS is empty, mention that in your report.
3. If the Japanese SRT is empty, play the WAV in the video's subfolder under the work folder to confirm the dialogue is audible. Look for `[anime-gen]` and `anime done` in that folder's `pipeline.log`. If a `.ja.srt.meta.json` file is available, check whether `entries` is zero and whether the `text` fields in `chunks` repeatedly contain long strings of exclamation marks.

Please report the app version, exact GPU model, driver version, memory profile and your findings in [GitHub Issues](https://github.com/chubbyk-uu/jp2zh-video-subs/issues). Share only relevant log excerpts with paths and dialogue removed. You can leave out the media and full logs.

## Reading progress between 95% and 99%

**GitHub releases up to v0.1.5** may still show a quality check while copying subtitles or cleaning up files. Check the last entry in `pipeline.log` in the video's subfolder under the work folder. The percentage alone cannot tell you whether GPU memory ran out.

**In the updated interface**, check the step shown in the job row.

- **95–97%** Optional quality checks include subtitle structure, speech coverage, gaps and report writing. If usable speech regions are missing, the tool may analyse the audio again and show the number of chunks processed.
- **97–99%** Check the job row for the current operation. Exporting, copying, verifying, cleaning up, saving results and waiting for the worker to exit can all take time. Disabled steps are skipped. Overall progress reaches **100%** once all tasks finish successfully and the worker exits.
- The current operation shows elapsed time after 10 seconds. An orange hint appears after 30 seconds without progress, followed by troubleshooting advice after 2 minutes. Audio reanalysis uses longer intervals of 90 seconds and 5 minutes. These reminders do not stop the job.
- Right-click the task and choose **Open task log** for details. Prefer **Copy diagnostics** when reporting issues. It includes the version, device, run settings, operation and error codes, excluding paths, subtitle text and raw logs.

## Recover after an interruption

| Situation | What to do |
| --- | --- |
| The app reports missing models | Open **Manage models…** and select the current configuration again. Click **Refresh** after manually changing model files |
| A job pauses for GPU memory | Free VRAM or choose a lower profile, then click **Continue unfinished tasks**. The app checks which completed stages can be reused |
| Copying failed | Check the output folder for existing subtitles. Close any player or editor holding the file open and check that the video drive is connected and writable before retrying |
| Cleanup or saving the completion record failed | Keep the work folder and select **Resume completed stages**. Staged queues and Japanese-only jobs can verify the outputs and finish interrupted cleanup. Check and back up any modified intermediates before proceeding |
| You cancelled a job or one video failed | Read the log, fix the issue, and click **Retry failed**. Enable **Resume completed stages** to reuse verified results, then click **Start** |
| The source is unavailable after restarting | Reconnect the drive, confirm the original path is available, and click **Start** |
| You want to rerun a completed job | Right-click it and choose **Reprocess with current settings**, then click **Start**. Clear **Resume completed stages** to start over |
| The EXE will not open | Check that all archive volumes were extracted. Run `launch-debug.cmd` in the program folder to see the error |
| The player does not show subtitles | Check for a subtitle beside the video or load it manually. Select the ASS for bilingual subtitles |

The app checks inputs, settings, models, and files before reusing a stage. Changing relevant settings can invalidate that stage. An interruption halfway through translation usually requires starting that video's translation again. [More troubleshooting (Chinese)](TROUBLESHOOTING.md)

The updated recognition rules in v0.1.5 may require transcribing an older job again on its first resume. A staged job can stop if its source, extracted WAV, model or subtitles change during processing. Check the files before retrying. Reprocessing a video flagged for review retries translation. For failure details, check `pipeline.log` in the video’s subfolder under the work directory. Check for private paths and dialogue before sharing logs.
