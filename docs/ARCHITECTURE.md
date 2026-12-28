# 项目架构与处理流程

## 1. 总体结构

```
                    ┌──────────────────────── 用户入口 ────────────────────────┐
                    │                                                          │
              run.cmd (CLI)                                        start_webui.cmd (Web)
                    │                                                          │
                    ▼                                                          ▼
          video2srt.py :: main()                                  webui.py :: Flask (127.0.0.1:8765)
                    │                                                          │
                    │                                     ┌────────────────────┼────────────────────┐
                    │                                     │                    │                    │
                    │                                 GET /            /api/list /api/scan      /api/start
                    │                              （内嵌单页 HTML/JS） （目录浏览/预扫描） （启动后台线程）
                    │                                                          │
                    │                                     ┌────────────────────┴────────────────────┐
                    │                                     │ _run_job（单文件）        _run_batch（文件夹）│
                    │                                     │   ↳ 共用 process_video     ↳ 循环 process_video│
                    │                                     └────────────────────┬────────────────────┘
                    ▼                                                          ▼
               ┌──────────────────────────────────────────────────────────────────────────┐
               │                          video2srt.py 核心管线                            │
               │                                                                          │
               │  extract_audio ──► load_whisper_model ──► transcribe ──► write_srt        │
               │    (ffmpeg)          (faster-whisper)       (VAD+beam)       │.srt        │
               │                                                               │          │
               │                                   非中文 & 需要翻译 ──► make_translator     │
               │                                                          (DeepSeek) ──► └─► .zh.srt
               └──────────────────────────────────────────────────────────────────────────┘
                    │                                │                                  │
                    ▼                                ▼                                  ▼
               ffmpeg / ffprobe            CTranslate2 + CUDA (或 CPU)             DeepSeek API
              （抽 16k 单声道 wav）        （本地 Whisper 推理，模型文件在 ./models/）
```

## 2. 两条入口，一条管线

| 入口 | 文件 | 说明 |
| --- | --- | --- |
| 命令行 | `run.cmd` → `video2srt.py::main()` | 适合脚本化/单次任务，直接调 `process_video()` |
| Web 界面 | `start_webui.cmd` → `webui.py` | Flask 单页应用；浏览器只负责选目录、看进度、下载字幕，不说话 |

Web 端不自己识别，只是把任务交给后台线程，然后轮询 `/api/status` 显示进度。两条入口最终都走 `video2srt.process_video()`，所以 CLI 和 Web 的行为完全一致。

## 3. Web 端路由

| 路由 | 作用 |
| --- | --- |
| `GET /` | 返回内嵌的单页 HTML（目录浏览、选项、进度条、队列） |
| `GET /api/list?dir=` | 浏览目录，返回盘符、子目录、视频文件；文件浏览器用 |
| `GET /api/scan?dir=&recursive=` | 预扫描文件夹，告诉前端有几个视频、是否已有字幕 |
| `POST /api/start` | 收到文件路径走单文件、收到文件夹走批量；开线程跑任务 |
| `POST /api/cancel` | 置位 `_cancel` 事件，下一个检查点抛 `Cancelled` |
| `GET /api/status` | 返回 `_job` 快照（阶段、百分比、当前字幕行、队列状态） |
| `GET /api/download?path=` | 只允许下载本任务生成的文件 |

状态管理：一个全局 `_job` 字典 + `_lock` 锁，同一时间只允许一个任务（`running` 时再 start 返回 409），`_cancel` 是 `threading.Event`。

## 4. 单文件流程（一步一步）

```
用户选文件
   │
   ▼
POST /api/start {path} ──► _job 重置为 running ──► threading.Thread(_run_job)
   │
   ▼
process_video(video)
   │
   ├─[1] 建临时目录，ffmpeg 抽音轨
   │      ffmpeg -i 视频 -vn -ac 1 -ar 16000 audio.wav -progress pipe:1
   │      解析 out_time_us 得到 0-100% 的抽取进度
   │
   ├─[2] 准备模型
   │      models/large-v3/model.bin 存在 → 直接用
   │      否则 hf_hub_download（默认 hf-mirror，禁用 xet）下载并回调进度
   │      device=auto → 有 CUDA 用 cuda/float16，否则 cpu/int8
   │      WhisperModel(路径, device, compute_type)
   │
   ├─[3] 语音识别
   │      whisper.transcribe(wav, language, beam_size=5,
   │                        vad_filter=True, min_silence_duration_ms=500)
   │      返回 (segments 生成器, info)；info.language 是检测到的语言
   │      逐段迭代：seg.start / seg.end / seg.text
   │      按 seg.end / duration 算百分比，逐条 emit 给前端显示
   │
   ├─[4] 写原文字幕
   │      write_srt → <视频名>.<语言>.srt
   │      每条：序号 / 00:00:00,000 --> 00:00:00,000 / 文本
   │
   ├─[5] 判断是否需要翻译
   │      识别语言不是 zh，且用户勾选了翻译
   │        → make_translator() 读 DEEPSEEK_API_KEY 或 .deepseek.key
   │        → 每次 20 条一批发给 DeepSeek（deepseek-chat, JSON 输出）
   │        → 校验返回条数，整批失败就逐条重试
   │        → write_srt → <视频名>.zh.srt
   │      识别语言是 zh → 跳过翻译
   │
   └─[6] 清理临时 wav（除非 --keep-wav），返回 {lang, files}
```

前端每 1 秒左右轮询 `/api/status`，拿到 `phase/pct/msg/lines/files` 渲染：进度条、当前识别出的字幕行、生成后的下载链接。

## 5. 文件夹批量流程

```
POST /api/start {path: 文件夹}
   │
   ▼
find_videos(文件夹, recursive)  遍历白名单扩展名
   │  (.mp4 .mkv .mov .avi .flv .wmv .webm .m4v .ts .mpg .mpeg .rmvb)
   ▼
_job.queue = [每个视频一条 pending 记录]
   │
   ▼
线程 _run_batch
   │
   ├─[1] 预判跳过：skip_existing 且 has_existing_srt()
   │      已有字幕的标 skipped，不进入待处理列表
   │      如果全部跳过 → 直接 done，不加载模型
   │
   ├─[2] 只加载一次模型 load_whisper_model()
   │      失败则整个批量任务报错退出
   │
   └─[3] 依次处理每个待处理视频
           ├─ 检查 _cancel，若取消则结束并汇报已完成数
           ├─ queue[i] 置 running
           ├─ process_video(v, whisper_model=已加载的模型)
           │     （复用同一个模型，不重复占显存）
           ├─ 成功：queue[i] 置 done，累计 files
           ├─ 失败：捕获异常，queue[i] 置 error，继续下一个
           └─ 取消：queue[i] 置 cancelled，结束循环
   │
   ▼
汇总：成功 X / 跳过 Y / 失败 Z，状态 done
```

批量模式里 `_job.lines` 只保留当前视频的字幕行，每个视频开始时清空；`queue` 里每项保留自己的状态、语言、生成文件，前端按队列渲染每个视频的结果。

## 6. 核心模块一览

| 文件 | 职责 |
| --- | --- |
| `video2srt.py` | 全部核心逻辑：抽音轨、模型准备与加载、识别、写 SRT、翻译、批量遍历、CLI |
| `webui.py` | Flask 服务 + 内嵌 HTML/JS 单页 + 任务线程与状态管理 |
| `download_model.py` | 备用：从 ModelScope 并发分块下载模型到 `./models/<名字>` |
| `set_key.py` / `set_key.cmd` | 交互式把 DeepSeek API key 写入 `.deepseek.key` |
| `requirements.txt` | Python 依赖：faster-whisper、av、flask、openai、nvidia-* |
| `run.cmd` / `start_webui.cmd` | Windows 一键入口（自动用 `.venv` 里的 Python） |

## 7. 关键设计点

- **流式**：`transcribe` 的 segments 是生成器，边识别边写进度；`extract_audio` 读 `-progress pipe:1`，大文件不整段进内存。
- **模型复用**：单文件每次加载，批量只加载一次并通过 `whisper_model` 参数传给 `process_video`。
- **取消**：`threading.Event`，在抽取、模型、每段识别、每批翻译前检查。
- **失败隔离**：批量中单个视频失败（无音轨/损坏）不会影响其他视频。
- **离线优先**：本地 `models/<名字>` 存在就不联网；下载默认 hf-mirror 并禁用 xet，避免卡死。
- **密钥不落仓库**：key 从环境变量或项目根目录 `.deepseek.key` 读取，`.gitignore` 已排除。
