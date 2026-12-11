# GUI 历史验收记录（2026 年 7–11 月）

[历史归档](README.md) · [当前 GUI 验收](../development/GUI_TEST_PLAN.md)

以下记录使用隔离的临时目录和测试副本；没有修改原始视频、现有 `outputs/` 或现有 `work/`。

### 2026-07-16 自动基线

| 项目 | 结果 |
|---|---|
| 提交 | `b6cec92` |
| 环境 | WSLg 源码版，Qt offscreen 自动测试 |
| AUTO-001 | PASS：`323 passed`，`git diff --check` 通过 |

### RUN-20260716-01：默认真实流程

| 项目 | 记录值 |
|---|---|
| 素材 | V1，30.177 秒日语对白测试副本 |
| ASR / 批大小 | Anime / 24 |
| 翻译 | GalTransl 7B |
| 设置 | 双语 ASS、复制最终字幕、保留全部中间产物 |
| 结果 | PASS：约 15 秒完成，状态 completed，进度 100% |

核对结果：WhisperSeg 日志确认 `CUDAExecutionProvider`；日中 SRT 均为 5 条；中文 SRT、
双语 ASS、术语报告存在且非空；视频旁 ASS 与输出 ASS 的 SHA-256 一致；ASS 中的
`Microsoft YaHei`、36/24 字号和四种样式均正确写入。

### RUN-20260716-02：清理策略

| 策略 | 质量报告 | 结果 |
|---|---|---|
| 成功后删除 WAV | 关闭 | PASS：仅 WAV 删除；日语 SRT、metadata、日志和最终输出保留 |
| 仅保留最终字幕、质检和日志 | 开启 | PASS：WAV、日语 SRT、metadata 删除；质量报告、日志、SRT、ASS、术语报告保留 |

### RUN-20260716-03：取消与断点续跑

| 项目 | 记录值 |
|---|---|
| 素材 | V3，120.133 秒日语对白测试副本；后接 V1 队列任务 |
| 取消时机 | GUI 控制器收到 ASR 阶段事件后请求取消 |
| 清理策略 | final_only |
| 取消结果 | PASS：V3 为 cancelled（17%）；后续 V1 保持 waiting；WAV 和 pipeline.log 保留，未执行成功清理 |
| 续跑结果 | PASS：勾选断点续跑后 V3 完成；日志明确记录 `Reusing existing audio`，说明 WAV 被复用，未完成 ASR/翻译/ASS 重新执行 |

### RUN-20260716-04：后端覆盖

| 项目 | 记录值 |
|---|---|
| 素材 | V1 |
| ASR / 翻译 | Qwen / Sakura 14B |
| 结果 | PASS：约 13 秒完成，状态 completed，进度 100%，生成 SRT 和双语 ASS |

结合 RUN-20260716-01，Anime、Qwen、GalTransl、Sakura 均已完成一次真实模型加载。

### RUN-20260716-05：队列与质量报告

| 项目 | 记录值 |
|---|---|
| 素材 | V1、V2 两条 30 秒测试副本 |
| 设置 | Anime + GalTransl，质量报告开启，复制关闭 |
| 结果 | PASS：日志按 V1 后 V2 顺序启动；两项均 completed 100%；各自 SRT、ASS、质量报告存在；汇总 metrics JSONL 恰有两条记录 |

### RUN-20260716-06：高级字幕样式

| 项目 | 记录值 |
|---|---|
| 素材 | V1 |
| 设置 | 自动换行关闭；中文/日文字号 42/26；修改中文和日文颜色 |
| 结果 | PASS：最终 ASS 的 ZH/JA 样式字段与字号、颜色设置一致；日志没有显示自动换行 |

### RUN-20260716-07：窗口内部布局与设备状态

| 项目 | 记录值 |
|---|---|
| 主窗口 | PASS：直接渲染 1280×720 和最小 1120×680；主要标签不换行，底部四个操作按钮均在窗口范围内 |
| 高级设置 | PASS：560×445 下翻译、字幕样式两个标签页及底部按钮完整显示 |
| 设备检测 | PASS：RTX 5080；PyTorch CUDA、ONNX Runtime CUDA provider、llama.cpp GPU offload 均可用 |
| 环境限制 | WSLg 的 `rdp-*` 屏幕坐标不能可靠映射到 Windows 工作区，顶层窗口默认位置和任务栏避让留到 Windows 原生绿色版验收 |

### RUN-20260716-08：可恢复失败后重试

| 项目 | 记录值 |
|---|---|
| 首次运行 | 损坏的 MP4 在 FFmpeg 提取阶段失败；任务为 failed、进度 0%，未生成最终 ASS |
| 修复与重试 | 用有效 V1 副本替换同一路径文件，执行失败任务重置和重新开始 |
| 结果 | PASS：旧错误被清除，任务从 waiting 完成到 completed 100%，中文 SRT 和双语 ASS 均生成 |

### RUN-20260716-09：标准 ASS 渲染

| 项目 | 记录值 |
|---|---|
| 渲染器 | FFmpeg `ass` 滤镜 / libass |
| 素材 | V1 与默认流程生成的双语 ASS |
| 结果 | PASS：Microsoft YaHei 正常加载；中文黄色 36 号、日文灰色 24 号及黑色描边正确；两行层级和底部边距正常，无重叠或越界 |
| 边界 | 证明 ASS 文件可被标准 libass 正确渲染；Windows 目标播放器仍需原生环境验收 |

### RUN-20260716-10：Windows 原生 CUDA 绿色目录

| 项目 | 记录值 |
|---|---|
| 环境 | Windows x64 原生进程；绿色目录内置 Python 3.12.10 和 FFmpeg 8.1.2 |
| GPU 基线 | RTX 5080；PyTorch 2.11.0+cu128 |
| 设备检测 | PASS：PyTorch CUDA、WhisperSeg ONNX CUDA session、llama.cpp GPU offload 均通过真实负载检查 |
| 素材 | V1，约 23 秒真实日语对白 |
| 设置 | Anime + GalTransl，ASR 批大小 6，翻译批大小 4，双语 ASS 开启，复制关闭 |
| 结果 | PASS：包内 FFmpeg 提取音频；Anime 生成 8 条日语并完成强制对齐；GalTransl 输出 8 条中文；最终 SRT 与双语 ASS 均生成 |
| 时间 | 约 63 秒，包含三个模型阶段的首次加载 |
| 重定位 | PASS：整个绿色目录移动到含中文和空格的新路径后，输出/工作路径随根目录更新，三个 CUDA 组件仍可用 |
| 路径兼容 | PASS：中文、空格和较长名称的输入/输出/工作目录完成全流程，最终 ASS 成功复制到源视频旁边 |
| 边界 | 尚未覆盖断开 WSL 后启动、其它 NVIDIA 电脑和 Qwen/Sakura 可选后端 |

### RUN-20260716-11：Windows 发布候选归档

| 项目 | 记录值 |
|---|---|
| 归档 | 程序包约 3.1 GB；默认模型包约 9.8 GB；分开发布 |
| 完整性 | PASS：两个归档均通过 SHA-256；程序包含逐文件大小/哈希清单，模型包含独立清单 |
| 首次解压缺陷 | 首版排除规则 `models/***` 误匹配 `transformers/models` 等第三方包目录，导致导入失败；改为根锚定 `/models/***` 并加入目录与实际 import 哨兵后修复 |
| 干净启动 | PASS：全新删除目标目录后解压两个归档；不使用项目 Python/pip，内置 Python 启动 GUI 并自动退出 |
| 设备检测 | PASS：RTX 5080 上 PyTorch CUDA、WhisperSeg 的真实 CUDA session、llama.cpp GPU offload 均为 true |
| 默认流程 | PASS：约 23 秒 V1 使用内置 FFmpeg、Anime、forced aligner、GalTransl 生成 8 条日文、中文 SRT 和双语 ASS；约 29 秒完成 |
| 断点续跑 | PASS：复用 WAV、日语 SRT 和中文 SRT，仅重建 ASS，不到 1 秒完成 |
| final_only | PASS：成功后工作目录仅保留 `pipeline.log`，最终 SRT、ASS 和术语表保留 |
| 运行中取消 | PASS：Anime 阶段创建取消文件后以退出码 130 结束；未生成最终字幕，无残留流水线子进程，WAV 和日志保留 |
| 许可证 | PASS：程序包含 Python/Qt-PySide/FFmpeg notices 与许可材料；模型包含四个默认模型的上游 model card、许可文本和状态清单 |
| 分发限制 | GalTransl 上游声明为 CC-BY-NC-SA-4.0 并明确禁止商业使用，因此默认模型包必须与程序包分离并保留非商业提示 |
| 边界 | 测试由 WSL 发起 Windows 原生进程；尚未验证 WSL 完全断开、第二台 NVIDIA 电脑及 Qwen/Sakura 可选模型包 |

### RUN-20260716-12：EXE、无黑框和细化总体进度

| 项目 | 记录值 |
|---|---|
| 启动器 | PASS：44 KB 原生 Windows GUI 子系统 EXE，仅依赖 Windows 系统 DLL；成功启动包内 `pythonw.exe` |
| 无控制台 | PASS：GUI 主流水线使用 `pythonw.exe`；流水线内部 subprocess 使用 `CREATE_NO_WINDOW`；原生完整流程完成 |
| 日志折叠 | PASS：显示/隐藏即时生效并写入 GUI 设置；隐藏后任务区扩展；失败状态自动重新显示日志 |
| 总体进度 | PASS：V1 实测依次显示场景分析、语音片段分析、模型加载、Anime 1/5 至 5/5、强制对齐 5/5、翻译 1/8 至 8/8，百分比从 0 单调增长到 100 |
| 流程结果 | PASS：通过 GUI controller 与 `pythonw.exe` 完成 Anime + GalTransl，生成中文 SRT 和双语 ASS |
| 自动测试 | `330 passed` |
| 制品状态 | 已由后续 RUN-20260716-13 重新生成最终 staging、程序包和四个模型包 |

### RUN-20260716-13：Windows CUDA 测试版候选与模型分包

| 项目 | 记录值 |
|---|---|
| 归档 | 程序 3,282,810,909 B；默认模型 10,422,393,080 B；Qwen ASR 3,471,565,149 B；Sakura 14B 8,050,332,879 B；性别模型 56,684,987 B |
| 分包结构 | PASS：默认包只含 Anime/WhisperSeg/Forced Aligner/GalTransl；三个可选包各自只含 Qwen ASR、Sakura 14B 或性别模型 |
| 许可 | PASS：Qwen ASR 附 Apache-2.0；性别模型附 MIT；默认翻译和 Sakura 14B 附 CC-BY-NC-SA-4.0 与非商业提示；各包保留对应上游模型卡 |
| 文件清单 | PASS：默认 31 项、Qwen 15 项、Sakura 4 项、性别 10 项逐文件 SHA-256 复核通过 |
| 归档完整性 | PASS：五个最终归档均通过总 `SHA256SUMS`；四个模型归档额外通过 `7z t` |
| 全新解压 | PASS：程序与四个模型包从零合并解压；七个模型目录、四份模型清单、空 GUI 配置和空输出/工作目录符合预期；实际 Transformers 导入成功 |
| CUDA 探测 | PASS：解压候选在 RTX 5080 上 PyTorch、WhisperSeg ONNX、llama.cpp 三项 CUDA 均为 true |
| 默认流程 | PASS：解压候选使用 Anime + GalTransl 完成约 23 秒样例，生成 8 条日文、中文 SRT 和双语 ASS，约 30 秒 |
| Qwen 可选包 | PASS：Windows 包内 Qwen ASR 加载两个 shard，WhisperSeg 使用 CUDA，完成 6 条识别；GalTransl 生成最终 ASS，约 20 秒 |
| Sakura 可选包 | PASS：Anime 生成 8 条日文，Sakura 14B GGUF 完成翻译并生成最终 ASS，约 29 秒 |
| 性别可选包 | PASS：包内 ECAPA 模型完成真实推理，8/8 cue 着色，male/female 各 4 条 |
| 原生 EXE | PASS：`jp2zh字幕工具.exe` 返回 0 并启动包内 `pythonw.exe`；GUI 进程有有效窗口句柄且可正常关闭 |
| 当前边界 | 仅 RTX 5080 一台 Windows 电脑；无第二块 NVIDIA 显卡的原生兼容性数据，因此定位为测试版候选 |

上述原生 EXE 文件名是 Beta 2 的历史测试记录。国际化开发版已将后续绿色包入口改为
`jp2zh-subtitle-tool.exe`；发布新测试版时需按新名称重新执行本节验证。

### RUN-20260717-14：Windows CUDA Beta 1 发布

| 项目 | 记录值 |
|---|---|
| Release | `v0.1.0-beta.1` 已作为 GitHub prerelease 发布，tag 指向 `9c2b93a` |
| 分发策略 | 只发程序包，不发第三方模型权重；用户按中英文安装说明使用包内 `hf.exe` 从 Hugging Face 下载 |
| 程序分卷 | `.001` 1,992,294,400 B；`.002` 1,290,993,518 B；重组 SHA-256 为 `6c92ab174627d3504b590789dbb09ea17db0aa5e6567899f2abae58a38830c86` |
| 完整性 | PASS：原始程序归档通过 `7z t`；两个分卷按顺序重组后与原归档 SHA-256 一致 |
| 图标 | PASS：EXE 内置 16–256 px 九档图标；Windows 成功从最终启动器提取 32 px 图标；Qt 窗口图标加载成功 |
| 隐私边界 | PASS：最终归档不包含 `config/gui.ini`、模型权重、示例视频或其他媒体文件 |
| 用户解压启动 | PASS：用户已解压最终程序包并启动 GUI；缺少模型时正确列出 6 个必需文件 |
| 已知提示问题 | 缺少 WhisperSeg ONNX 时设备栏显示“语音切分 CPU”；该问题已由后续 RUN-20260717-15 修复和复测 |

### RUN-20260717-15：GUI 进程与设备状态加固

| 项目 | 记录值 |
|---|---|
| 源码版本 | `6974e93` (`Harden GUI process and device handling`) |
| 自动测试 | PASS：`336 passed`；包括 CrashExit + 退出码 0 仍标记失败、单实例锁、运行时目录清理和 VAD 四态文案 |
| Windows launcher | PASS：MinGW `-Wall -Wextra -Werror` 完整链接成功；`SystemRoot`、环境变量和路径截断均有失败检查 |
| package 刷新 | PASS：仅同步程序脚本并重编译原生 EXE；源码与 package 的 5 个变更脚本 SHA-256 逐一一致 |
| Windows 用户验收 | PASS（人工）：重复启动第二个 GUI 时出现单实例提示；临时移走 models 后显示“语音切分 未检测（缺少模型）” |
| 完整流程 | PASS（人工）：Windows GUI 正常完成一次实际任务；结束后 `work/.gui` 未留下本次 UUID 运行目录 |

### RUN-20260717-16：Windows CUDA Beta 2 发布

| 项目 | 记录值 |
|---|---|
| Release | `v0.1.0-beta.2` 已作为 GitHub prerelease 发布，tag 指向 `b1d4e5f` |
| 程序分卷 | `.001` 1,992,294,400 B；`.002` 1,290,993,726 B；重组 SHA-256 为 `ff8aed50b5310995c3bc30c80c048a1b3da5b1b57371601f1ec510d5cd01f085` |
| 完整性 | PASS：原始程序归档和直接从 `.001` 识别的两分卷均通过 `7z t`；流式重组 SHA-256 与原归档一致 |
| 隐私边界 | PASS：归档不包含模型、`config/gui.ini`、运行锁、work、outputs、用户/示例视频或字幕 |
| 远端资产 | PASS：2 个程序分卷、2 个中英文安装说明和 2 个 SHA-256 文件均为 `uploaded`；release 非 draft 且为 prerelease |

### RUN-20260720-17：三种字幕目标与 Windows CUDA 绿色目录

| 项目 | 记录值 |
|---|---|
| 自动测试 | PASS：`371 passed`；`git diff --check` 和 Windows 打包脚本语法检查通过 |
| Windows 运行时 | PASS：绿色包自带 OpenCC 1.4.1；`s2t` 转换保持 SRT 索引和时间轴 |
| Sugoi 模型 | PASS：源文件与 Windows 包内 Q4 模型 SHA-256 均为 `d34cdc5f1be98091fdef6cedaf0a84978ca17c785a7b99c57ca22e44d4687b77` |
| 运行设备 | PASS：RTX 5080；PyTorch CUDA、WhisperSeg CUDAExecutionProvider、llama.cpp GPU offload 均为可用 |
| 简体流程 | PASS：Windows 原生 Anime + GalTransl 生成 `.zh-s.srt/.zh-s.ass` |
| 繁体流程 | PASS：Windows 原生 Anime + GalTransl + OpenCC `s2t` 生成 `.zh-t.srt/.zh-t.ass` |
| 英文流程 | PASS：Windows 原生 Anime + Sugoi 生成 `.en.srt/.en.ass`；10 条批处理无回退；该次运行当时使用 42 字符按词边界换行，当前默认值已调整为 60 |
| 字体 | PASS：英文目标顶行默认 Arial，日文底行继续使用 Microsoft YaHei |
| 测试素材 | 23 秒非成人日语对话样例；工作和输出均限制在隔离的 Windows 测试目录 |
| 当时尚未执行 | 新程序归档、解压复验与新 Beta 发布；归档/解压/发布已由 RUN-20260720-18 完成，完整人工 GUI 三目标切换仍属 Beta 反馈矩阵 |

### RUN-20260720-18：Windows CUDA Beta 3 发布

| 项目 | 记录值 |
|---|---|
| Release | `v0.1.0-beta.3` 已作为 GitHub prerelease 发布，tag 指向 `be0a255` |
| 自动测试 | PASS：`385 passed`；Shell 语法、文档链接和 `git diff --check` 通过 |
| 分发策略 | 只发布程序包；模型权重仍由用户按包内 `INSTALL-CN.txt` / `INSTALL-EN.txt` 从 Hugging Face 下载 |
| 程序分卷 | `.001` 1,992,294,400 B；`.002` 1,291,825,906 B；重组 SHA-256 为 `c7ae7296648c585122c10205af6bfa407452fb09075801a37ae14cfb333b1fc4` |
| 完整性 | PASS：原始 `.7z` 通过 SHA-256；两个分卷各自通过 SHA-256；顺序拼接结果与原始归档哈希一致 |
| 发布边界 | PASS：程序包含 `jp2zh-subtitle-tool.exe` 和两份安装说明，不含模型权重、旧中文 EXE、`config/gui.ini`、运行锁或用户数据 |
| 全新解压 | PASS：28,136 个文件完整解压；包内 Transformers 实际导入成功；空模型目录和空输出/工作目录符合程序-only 发布策略 |
| 原生启动 | PASS：解压目录的 Windows EXE 启动有效 GUI 窗口并正常关闭；单实例锁和 `work/.gui` 临时文件正常清理 |
| 远端资产 | PASS：两个程序分卷、两份安装说明和两份 SHA-256 文件均为 `uploaded`；release 非 draft 且为 prerelease |
| 延续证据 | 简体、繁体和实验性英文的 Windows CUDA 完整流程沿用 RUN-20260720-17 的同代码 package 验证；最终归档后的变更仅为发布文档 |

### RUN-20260724-19：Windows CUDA Beta 4 发布

| 项目 | 记录值 |
|---|---|
| Release | `v0.1.0-beta.4` 已作为 GitHub prerelease 发布，tag 指向 `fbccddc` |
| 源码验证 | PASS：`401 passed`；Ruff、Python 编译、依赖一致性、Shell 语法、Markdown 链接和 `git diff --check` 均通过 |
| 增量 staging | PASS：只同步程序层并输出 `Reusing unchanged staged runtime`；没有重建 runtime 或打包模型 |
| 原始程序归档 | 3,284,128,574 B；SHA-256 为 `0ed529675342f095411f63b7d5fa33b674497012c06357a8e3a951e26ada0f6b` |
| 程序分卷 | `.001` 1,992,294,400 B，SHA-256 `7529e293d0af20fdef2fe8065e96633495b96eac39f840208cc20acc21b5c5d3`；`.002` 1,291,834,174 B，SHA-256 `c07fd7d2719f9f361766e1c71a15f821caf65a6b865fcea39b0f01f09c88e5b0` |
| 完整性 | PASS：原始归档和两个分卷各自通过 SHA-256；流式顺序重组哈希等于原始归档；从 `.001` 识别两卷执行 `7z t` 无错误 |
| 全新解压 | PASS：28,139 个文件、8,202,711,383 B 完整解压；包内 Transformers 实际导入成功 |
| 发布边界 | PASS：包含根目录和 `app` 内的 MIT LICENSE；不含模型权重、`config/gui.ini`、运行锁、媒体、字幕、用户输出或开发机路径 |
| 运行时与 GUI | PASS：解压后的 PyTorch 2.11.0+cu128 识别 RTX 5080 CUDA；CLI 帮助和非法后端组合提前拒绝正常；隔离配置 GUI 显示 2 个 ASR、3 种字幕目标并正常退出 |
| 远端资产 | PASS：两个程序分卷、两份安装说明和两份 SHA-256 文件均为 `uploaded`，名称和字节数与本地一致；四个小型资产重新下载后逐字节匹配 |

### RUN-20260724-20：Windows CUDA Beta 5 下载器热修复发布

| 项目 | 记录值 |
|---|---|
| Release | `v0.1.0-beta.5` 已作为 GitHub prerelease 发布，tag 指向 `934ed5f`；Beta 4 已标记为 superseded |
| 修复原因 | Beta 4 安装说明调用 pip 生成的 `runtime\Scripts\hf.exe`，其中嵌入打包机 Python 绝对路径，绿色目录移动后无法启动 |
| 修复内容 | 根目录新增可迁移 `hf.cmd`，通过相对路径调用随包 Python，并在模型下载期间清除推理专用 offline 环境变量；中英文安装命令全部改用该入口 |
| 源码验证 | PASS：`403 passed`；Ruff、Shell 语法和 `git diff --check` 通过 |
| 增量 staging | PASS：只同步程序层并输出 `Reusing unchanged staged runtime`；不重建 runtime、不复制或归档模型 |
| 原始程序归档 | 3,284,128,470 B；SHA-256 为 `79c7b4ff2af8d91f5002aff910fdad2907a0987f220b46ea082a4d90b5710648` |
| 程序分卷 | `.001` 1,992,294,400 B，SHA-256 `454b50d6282b5c229821be425c200d1389efe5c3683de69cf5ef9bd0993063d3`；`.002` 1,291,834,070 B，SHA-256 `f07e9070b7905bd1d34bb267ff8467b0e32f532871430d13e77be536631e75b5` |
| 完整性 | PASS：原始归档和两个分卷各自通过 SHA-256；顺序拼接结果与原始归档哈希一致；原始归档 `7z t` 无错误 |
| 全新解压 | PASS：28,140 个文件、8,202,711,989 B 完整解压；Transformers 实际导入成功；`hf.cmd version` 返回 huggingface_hub 0.36.2 |
| 联网安装 | PASS：从全新解压目录通过 Windows 本机 HTTP 代理调用 `hf.cmd`，实际下载 `litagin/anime-whisper` 的 1,268 B `config.json` |
| 远端资产 | PASS：两个程序分卷、两份安装说明和两份 SHA-256 文件均为 `uploaded`；GitHub 返回的大小和 SHA-256 digest 与本地一致 |

### RUN-20260727-21：GUI 模型管理器与下载完整性加固

| 项目 | 记录值 |
|---|---|
| 当前状态 | 开发版已增量同步到 Windows portable package；尚未重建、压缩或上传下一版 Release |
| 自动测试 | PASS：`470 passed`；Ruff 和 `git diff --check` 通过 |
| 模型目录 | PASS：8 个目录均限制下载文件集合并固定 40 位 upstream revision；远端 metadata 必须解析到相同 revision |
| 兼容下载安全 | PASS：拒绝绝对路径/目录穿越/符号链接目标；断点文件绑定仓库、revision、文件名、大小和远端内容标识；完成前校验大小及可用的 SHA-256/Git blob identity |
| Xet 行为 | PASS：原生传输接入字节回调；界面说明进度可能成批更新；原生失败自动切换兼容 HTTP 时主状态区可见，不依赖展开详情 |
| 代理边界 | PASS：GUI 仅接受无认证的显式 HTTP/HTTPS 主机和端口；用户名/密码及其他 URL 形态不会写入设置；未勾选时下载子进程清除继承的 HTTP/HTTPS/ALL_PROXY |
| 模型与缓存 | PASS：完整最终文件会清理已失效的相邻断点；删除模型与共享 Xet 缓存分开；清空共享缓存需二次确认且保留已安装模型 |
| Windows package 探针 | PASS：包内 Python 编译下载器与模型管理器；离屏构造模型管理窗口并验证无认证代理文案、缓存按钮和代理正规化 |

### RUN-20260727-22：v0.1.0 发布前 Anime 批处理验收

| 项目 | 记录值 |
|---|---|
| 自动测试 | PASS：`477 passed`；Ruff 通过 |
| Anime 文本批处理 | PASS：所选 ASR 批大小同时用于 Anime 文本生成；显存不足时自动拆分批次并保持输出顺序 |
| A/B 识别语义 | PASS：79 个真实片段在批大小 1/4/8/16/24 下未出现词语变化；仅观察到一处标点差异 |
| Windows 完整流程 | PASS（人工）：用户在最新 Windows portable package 上完整处理一次视频，流程与输出正常 |
| 补充硬件证据 | PASS（人工、用户报告）：此前 portable package 已在 12 GB RTX 4080 Laptop + i7-1165G7 环境完成实际任务；弱 CPU 下较大批次可能让 GPU 等待供数，需按实测速度降低批次 |
| 发布边界 | 英文翻译继续标注为实验性并建议人工复核；其它 NVIDIA GPU/驱动组合仍未逐一验证 |

### RUN-20260727-23：v0.1.1-dev OOM 与模型下载状态修复

| 项目 | 记录值 |
|---|---|
| 自动测试 | PASS：`480 passed`；Ruff、Python 编译、Shell 语法和 `git diff --check` 通过 |
| OOM 粘滞退避 | PASS：模拟 GPU 最大批量 6 时，120 条/初始批量 24 的 OOM 次数从 15 降为 2；输出顺序保持不变，后续批次固定使用已验证的 6 |
| 模型运行状态 | PASS：主流水线和主 GUI 仍只按 `required_files` 判断模型能否推理，不会因非必需文件断点阻止已有模型运行 |
| 模型下载状态 | PASS：模型管理器和下载队列按全部 `filenames` 判断是否下载完成；required 文件齐全但非必需文件仍有断点时会继续下载，不再静默跳过 |
| 本轮边界 | 按用户要求仅完成源码修复、测试和提交；不刷新 Windows package，不构建/解压归档，也不发布 GitHub `v0.1.1`（该边界已由 RUN-20260728-24 取消） |

### RUN-20260728-24：v0.1.1 发布

| 项目 | 记录值 |
|---|---|
| 自动测试 | PASS：`480 passed`；Ruff 通过 |
| 版本号 | PASS：`scripts/app_version.py` 由 `0.1.1-dev` 提升为 `0.1.1`，`APP_BUILD` 为 `2026.07.28-release`；`test_app_version` 与 `test_gui_window` 的版本断言通过 |
| 发布说明 | PASS：`packaging/windows/RELEASE_NOTES.md` 重写为 v0.1.1 patch 版，仅列 OOM 粘滞退避与模型下载状态两项修复，并声明无 CLI/配置/输出格式变更 |
| 文档链接 | PASS：README、README-CN、USAGE 共 5 处 `releases/tag/v0.1.0` 改为 `releases/latest`，后续发版不再需要改文档 |
| 计划文档 | PASS：删除 `docs/PLAN.md` 中与同文档 Completed 列表第 3 条冲突的 "Planned semantic-scene boundary reconciliation" 残留章节；该功能已由 `_reconcile_semantic_scene_groups` 实现并有 4 项测试覆盖 |
| 硬件复跑 | PASS（人工、用户报告）：RTX 5090 本机在绿色包上完成多个视频的完整流程，输出正常。该机显存足够容纳所选批量，全程未触发 OOM，因此**退避路径未在真实硬件上被执行**，其证据仍只来自 RUN-20260727-23 的模拟测量 |
| 复跑所用构建 | 用户测试的包暂存自 `b5efbc2`；发布 commit 与之的源码差异仅 `scripts/app_version.py` 的版本字符串（`RELEASE_NOTES.md` 不进包），无行为变化，故该硬件结论对本次发布有效 |
| Windows package | PASS：从发布 commit 重新暂存（运行时指纹未变，复用已暂存运行时，仅同步 `app/`）；`prepare-release-candidate.sh` 的发布边界排除与开发路径扫描通过；归档 28,145 文件 / 8,202,897,320 字节，压缩后 3,284,173,837 字节 |
| 归档完整性 | PASS：整包 SHA-256 `bf725a279094b580b3d3feab39bfa24517110a8cf1837e58cb2d930c712db52c`；按 v0.1.0 规格切为 1900 MiB 分卷，`cat .001 .002 \| sha256sum` 与整包哈希逐字节一致 |
| 全新解压验收 | PASS：`extract-release-candidate.sh` 解压 28,145 文件成功，包内 Python 正常报出 huggingface_hub 0.36.2；复扫未见开发机绝对路径。 `models`、`outputs`、`work` 全空，无视频、字幕或设置残留 |
| 版本号三层确认 | PASS：`package/`、`release/staging/program/`、以及从最终归档解压回的 `release/extracted/` 三处 `app_version.py` 均为 `0.1.1 (2026.07.28-release)`；两项修复在解压产物中确认存在（`effective_batch_size` 4 处、`model_download_state` 1 处） |
| GitHub Release | PASS：tag `v0.1.1` 指向 `6ee530c`；采用草稿→上传→发布流程，避免上传中途失败留下无附件的公开版本；正式版非 prerelease，`/releases/latest` 已确认解析到 `v0.1.1` |
| 发布资产 | PASS：6 个资产字节数与本地文件逐一吻合 —— `…program.7z.001` 1,992,294,400；`…program.7z.002` 1,291,879,437；`SHA256SUMS` 111；`SHA256SUMS.parts` 230；`INSTALL-CN.txt` 5,141；`INSTALL-EN.txt` 5,475 |
| 上传后校验边界 | 仅核对了资产字节数（足以排除截断），**未重新下载归档比对哈希**；端到端校验依赖随发布提供的 `SHA256SUMS.parts` |

### RUN-20261112-25：v0.1.2-rc.1 本地 Windows 候选

本轮更新 Windows 程序包，使用含未提交修复的工作区快照；没有创建 tag 或发布 GitHub Release。
模型权重与运行依赖未变，旧正式版、测试素材和历史归档保留。

| 项目 | 结果 |
|---|---|
| 版本 | `0.1.2-rc.1 (2026.11.12-candidate)` |
| 修复范围 | 队列路径冲突、日志路径保护、跨进程锁及独立临时文件、GUI 相对路径、翻译最终校验、VAD 续跑身份、递归重定时及 Windows 盘符路径 |
| Linux 自动检查 | PASS：完整 `633 passed`，两个已有 librosa 警告；Ruff 与差异检查通过 |
| Windows 原生回归 | PASS：在候选包 Python 3.12.10 / PySide6 6.11.1 下，使用原生 Windows Qt 后端运行相关 `160 passed`；覆盖文件锁竞争及进程终止释放、不同 TEMP 的互斥、GUI 进度与取消、翻译失败保护、重定时、版本及打包脚本 |
| 原生布局 | 修复 Windows 样式表最小高度与固定 32px 高度的冲突；两项布局回归复测通过 |
| 测试依赖隔离 | pytest 及纯 Python 测试依赖放在候选验收目录，不写入发行运行环境 |
| 程序归档 | PASS：原生 Windows 7z 重新打包，排除 `__pycache__`／`.pyc`／`.pyo`；28,160 文件、8,203,043,538 字节，归档 3,284,218,927 字节；`7z t` 通过 |
| SHA-256 | `7c0950e0ecc8506b5ec64d2f8fd3234b096931a12b2e6f63b5ee6de21c05f383`，另附 `SHA256SUMS` |
| 全新解压 | PASS：`extract-release-candidate.sh ... program` 校验哈希并重新解压，检查启动器、目录、语言目录、许可证及无模型／字幕／个人配置边界；Transformers 导入和 `hf.cmd version` 正常；应用文本开发路径复扫零命中 |
| 解压产物运行 | PASS：独立 Python 确认为 `0.1.2-rc.1 (2026.11.12-candidate)`，识别 RTX 5080 CUDA；新文件锁和原子写入正常；暂存包原生 GUI 已实际启动并自动关闭 |
| 本地人工验收准备 | 已将候选程序同步到原有模型的 Windows 绿色目录，旧程序文件另行备份；版本确认为 rc.1，默认模型缺失文件数为 0。升级前后 `models`／`outputs`／`work` 的文件清单、大小和修改时间摘要，以及 `gui.ini` 内容哈希一致 |
| 发布边界 | 仅本地程序候选，不包含模型、素材、字幕、个人配置；本轮未重跑真实模型全片和完整桌面人工验收，不能视作正式发布验收全部通过 |

### RUN-20261112-26：rc.1 翻译误中止修复与 rc.2 回归

用户验收时第一部视频成功，第二部在第 263 条短发声翻译处失败。根因是 rc.1 新增的
假名残留硬校验；真实模型连续三次回显该条，正常 `stop` 结束，并非 GPU 不可用或显存不足。
同批新增的空译、重复／失控硬校验也可能误中止整片，已一并改为逐条恢复及显式复核提示；
实验性英文后端也采用逐条标记。路径冲突、真实模型运行异常及磁盘写入失败仍会停止任务。

| 项目 | 结果 |
|---|---|
| 版本 | `0.1.2-rc.2 (2026.11.12-candidate)`，本地热修复，未提交／发布 |
| Linux 自动检查 | PASS：完整 `658 passed`，两个已有 librosa 警告；Ruff 与差异检查通过 |
| Windows 原生回归 | PASS：候选包运行时及原生 Windows Qt，`185 passed`；覆盖中文／英文单条恢复、持续空译、短发声、假名专名、重复、真实模型失败保护、简繁复核报告及 GUI 三语言复核状态 |
| 冻结 ASR 全量翻译 | PASS：使用失败视频已保留的 336 条日文字幕；Windows RTX 5080、GalTransl、全部层请求 GPU offload，实际 CUDA 设备初始化日志可见；耗时 34.42 秒 |
| 字幕完整性 | PASS：336 条编号及开始时间全部对应，最后一条为 336；第 263 条使用保守拟音，复核报告共 1 条，没有空白／丢槽或中途退出 |
| 安装目录全流程重试 | PASS：原有 Windows 目录使用 `--resume --bilingual --cleanup-policy final_only`，验证复用 WAV／日文字幕，仅重跑翻译并生成完整 SRT／双语 ASS；ASS 已复制到视频旁，事件记录完成及 1 条复核，无失败事件；成功翻译清单未生成，中间产物保留 |
| 安装目录 GUI | PASS：原生 Windows Qt 启动及关闭，显示 rc.2 版本和“已完成（1 条需复核）”；使用独立测试设置，未改用户 `gui.ini` |
| 复核语义 | `.review.json` 保留原文、候选、处理及编号时间；GUI 显示已完成及复核数量；含复核项的结果不生成成功翻译清单，保留 ASR／音频中间产物供重试 |
| 部署 | 已备份并更新原有含模型的 Windows 程序目录；更新操作前后模型、工作／输出目录元数据摘要和 `gui.ini` 哈希一致 |
| 归档边界 | RUN-20261112-25 的 rc.1 压缩包保留作历史产物，未包含本次热修复，不能用于 rc.2 验收；本轮更新的是现有程序目录 |

### RUN-20261112-27：v0.1.2 正式发布准备

用户确认 Windows 修复版本验收无问题，并授权发布正式 Release。应用版本提升为
`0.1.2 (2026.11.12-release)`；运行依赖与模型保持不变，功能验证沿用 RUN-20261112-26
及本轮版本检查。发布包从提交后的源码构建，排除模型、个人配置、视频、字幕、缓存及测试数据；
完整归档和分卷校验、全新解压与原生 Windows 运行检查通过后，经代理上传到草稿 Release，
附件齐全才转为正式发布。归档哈希随 Release 附件提供。

### RUN-20261112-28：v0.1.2 正式发布完成

| 项目 | 结果 |
|---|---|
| 用户验收 | 用户确认 Windows 修复版本正常，并授权正式发布 |
| 发布源码 | `v0.1.2` 指向 `c5ceb4389e4a039747ffcba50faa3598e15ca084`；应用版本为 `0.1.2 (2026.11.12-release)` |
| 验证基线 | 沿用 658 项 Linux／185 项 Windows 功能回归；正式版本号相关 15 项检查及 Ruff、差异检查通过 |
| 全新归档 | 28,161 个文件、8,203,055,894 字节；压缩包 3,284,221,378 字节，`7z t` 通过；包内无模型、个人设置、输出字幕、工作数据及 Python 字节码 |
| 原归档 SHA-256 | `b0dbbaaafb90057cb43ea985b6beabda1a7ce23bb0f381db2654249cf691c903` |
| 全新解压 | 64 个程序源码／资源文件逐一与发布提交一致；Transformers、`hf.cmd`、原生 Windows Qt、CLI、FFmpeg、RTX 5080 CUDA、原子写入及复核状态显示检查通过 |
| 分卷 | `.001` 为 1,992,294,400 字节，`.002` 为 1,291,926,978 字节；逐卷回读哈希及重组后完整哈希一致，另附 `SHA256SUMS`／`SHA256SUMS.parts` |
| 发布 | 经代理上传两个分卷、两份校验文件和中英文安装说明；服务端 6 个附件的大小／SHA-256 全部匹配后，草稿转为正式版；`/releases/latest` 已确认解析到 [v0.1.2](https://github.com/chubbyk-uu/jp2zh-video-subs/releases/tag/v0.1.2) |
| 模型与本机 | 模型及运行依赖未更新；本机验收目录版本同步为正式版，现有模型和用户数据保留 |

## 当时尚未覆盖的人工验收

以下项目尚未用真实桌面手工操作逐项勾选，保留 `NOT RUN`：系统文件对话框、真实桌面
拖放、窗口缩放、设置持久化、字幕播放器渲染、所有高级对话框按钮，以及
Windows 绿色目录版的 WIN-008。它们不应因上述自动或程序化 GUI 调用而标记为已通过。
2026-11-12 用户已确认当前 Windows 修复版本验收通过并授权正式发布；上述逐项记录仍保留其
原始覆盖边界，不据此声称本轮重新执行了所有历史人工用例。
