# 项目架构与处理流程

## 0. 先看白话版

程序分两块：一块负责真正处理视频（`video2srt.py`），一块负责网页界面（`webui.py`）。命令行和网页两种用法最后都走同一套处理流程，效果完全一样。

**处理一个视频，它是这么干的：**

1. **把声音单独抽出来**：视频里画面和声音是混在一起的。程序先让 ffmpeg 把声音抽出来，转成一段只有声音的文件（16k 单声道 wav，可以理解成「识别专用的录音文件」），画面直接扔掉。
2. **告诉你抽到哪了**：抽声音可能要几十秒。ffmpeg 干活时会一行行报「已经处理到第几秒了」，程序拿「已处理的秒数 ÷ 视频总长」算出百分比发给网页，进度条就动起来。
3. **准备「识别员」**：识别语音用的是 Whisper（faster-whisper 实现）。程序先看本地 `models/` 里有没有存好，有就直接加载，不再上网下载。有显卡就用显卡算，没有就退回 CPU，只是快慢不同。
4. **先弄清说的是什么语言**：程序会拿声音的前若干段来投票判断语言（采样 10 段、置信度门槛 0.7），比只看开头一句更稳——开头没对白的时候不容易判错。
5. **听写**：显卡上会开「批量并行」模式，把整段声音切成一个个 30 秒的小块同时送去识别，速度比一句一句串着跑快 3 倍左右。每识别出一段就顺手更新进度、把文字发到网页上滚动显示。
   - 程序**默认不启用** VAD（自动跳过静音的那套逻辑），因为实测它在轻声、背景音重的素材上会把人声一起裁掉，导致漏句。
   - 代价是静音段里 Whisper 有时会自己「编」出句子。所以程序会按每段自带的 `no_speech_prob`（静音概率）过滤掉明显的幻觉句，再把连续几百个重复字符的复读句折叠掉。
6. **存成字幕文件**：把「时间 + 文字」按 SRT 格式写进文件，名字是「视频名.语言.srt」，比如日文视频得到 `xxx.ja.srt`。
7. **要不要再翻成中文**：听出来是中文就到此结束。如果是别的语言且勾了「翻译成中文」，就交给翻译引擎（**DeepSeek 云端** 或 **本地/局域网上的模型**，界面里可选）。翻译前先把重复句去掉（同一句只翻一次），再每 50 条打包、5 路并发发出去；翻好后配上原来的时间，写一个 `xxx.zh.srt`。
   - 某批发失败不会整批作废：先对半拆开重试，拆到只剩几条还不行就逐条翻，实在不行保留原文。
   - 但如果大面积失败（失败比例超过 30%）或者余额不足、key 无效这类硬错误，程序会直接停下报错，而不是默默写出一份「全是原文」的假中文字幕。
8. **收尾**：抽出来的临时音频用完就删，然后告诉网页「好了」，网页上出现下载链接。

**批量处理一个文件夹时**：先把文件夹里所有视频找出来排个队，已经有字幕的先跳过（全都有字幕就直接结束，连模型都不加载）。然后识别模型只加载一次，排队的视频挨个处理。某个视频坏了（比如没声音），只把它标成失败，接着处理下一个，不影响别的。

**另外两点**：网页不是干等着，任务在后台线程里跑，网页每隔一小会儿问一句「现在到哪了」，所以能看到进度条一点点动、字幕一行行冒出来；随时点取消，程序会在下一个动作前停下来，已经生成的字幕会保留。

下面第 1 节起是给想看技术细节的人准备的。

## 1. 总体结构

```
                    ┌──────────────────────── 用户入口 ────────────────────────┐
                    │                                                          │
              run.cmd (CLI)                                        start_webui.cmd (Web)
                    │                                                          │
                    ▼                                                          ▼
          video2srt.py :: main()                                  webui.py :: Flask (127.0.0.1:8765)
                    │                                                          │
                    │                                     ┌────────┬────────┬──┴───────┬─────────────┐
                    │                                  GET /   /api/list  /api/scan  /api/start   /api/local-model
                    │                                （内嵌页面）（目录浏览）（预扫描）（起后台线程）（本地模型地址读写）
                    │                                                          │
                    │                                     ┌────────────────────┴────────────────────┐
                    │                                     │ _run_job（单文件）        _run_batch（文件夹）│
                    │                                     │   ↳ 共用 process_video     ↳ 循环 process_video│
                    │                                     └────────────────────┬────────────────────┘
                    ▼                                                          ▼
               ┌───────────────────────────────────────────────────────────────────────────────┐
               │                          video2srt.py 核心管线                                  │
               │                                                                                │
               │  extract_audio ──► load_whisper_model ──► _transcribe_audio ──► write_srt       │
               │    (ffmpeg)        (faster-whisper)       (Batched + 过滤)      │ .<lang>.srt   │
               │                                                                 │               │
               │                            非中文 & 需要翻译 ──► make_translator  │               │
               │                                    deepseek / local ──► .zh.srt  ◄┘               │
               └───────────────────────────────────────────────────────────────────────────────┘
                    │                             │                            │
                    ▼                             ▼                            ▼
               ffmpeg / ffprobe          CTranslate2 + CUDA(或 CPU)       DeepSeek API
              （抽 16k 单声道 wav）       （本地 Whisper，models/ 目录）   或 本地/局域网 OpenAI 兼容服务
```

## 2. 两条入口，一条管线

| 入口 | 文件 | 说明 |
| --- | --- | --- |
| 命令行 | `run.cmd` → `video2srt.py::main()` | 适合脚本化/单次任务，直接调 `process_video()` |
| Web 界面 | `start_webui.cmd` → `webui.py` | Flask 单页应用；浏览器只负责选目录、看进度、下载字幕，不参与计算 |

Web 端不自己识别，只是把任务交给后台线程，然后轮询 `/api/status` 显示进度。两条入口最终都走 `video2srt.process_video()`，所以 CLI 和 Web 的行为一致。

命令行参数（`main()`）：

| 参数 | 作用 |
| --- | --- |
| `input` | 视频文件或包含视频的文件夹 |
| `-o / --outdir` | 字幕输出目录，默认与各视频同目录 |
| `--model` | whisper 模型：`tiny/base/small/medium/large-v3`（默认 large-v3） |
| `--device` | `auto` / `cpu` / `cuda` |
| `--compute-type` | CPU 默认 `int8`，CUDA 默认 `float16` |
| `--lang` | 强制语言，默认自动检测 |
| `--no-translate` | 非中文也不翻译 |
| `--translator` | 翻译引擎：`deepseek`（默认）/ `local` |
| `--trans-model` / `--trans-url` | 覆盖翻译模型名 / 服务地址 |
| `--vad` | 启用 Silero VAD 静音裁剪（**默认关闭**） |
| `--keep-wav` | 保留抽出的 wav |
| `--no-recursive` | 文件夹不遍历子目录 |
| `--skip-existing` | 已有同名 `.srt` 就跳过 |

## 3. Web 端路由

| 路由 | 作用 |
| --- | --- |
| `GET /` | 返回内嵌的单页 HTML（目录浏览、选项、进度条、队列） |
| `GET /api/list?dir=` | 浏览目录，返回盘符、子目录、视频文件 |
| `GET /api/scan?dir=&recursive=` | 预扫描文件夹，告诉前端有几个视频、是否已有字幕 |
| `POST /api/start` | 收到文件路径走单文件、收到文件夹走批量；开后台线程 |
| `POST /api/cancel` | 置位 `_cancel` 事件，下一个检查点抛 `Cancelled` |
| `GET /api/status` | 返回 `_job` 快照（阶段、百分比、当前字幕行、队列状态） |
| `GET /api/translators` | 探测两个翻译引擎当前是否可用（DeepSeek 有没有 key、本地服务能不能连上） |
| `GET /api/local-model` | 读出当前本地模型地址 / 模型名，并顺带探测一次 |
| `POST /api/local-model` | 保存 `{url, model}` 到 `settings.json`，并立刻探测连通性 |
| `GET /api/download?path=` | 只允许下载本任务生成的文件 |

状态管理：一个全局 `_job` 字典 + `_lock` 锁，同一时间只允许一个任务（`running` 时再 start 返回 409），`_cancel` 是 `threading.Event`。

前端在选项区多了两个控件：`翻译引擎` 下拉框（DeepSeek / 本地模型），以及选「本地模型」时才展开的 `本地模型地址` + `模型` 输入框和「测试并保存」按钮；下方一行提示会实时显示「本地模型已就绪：模型名 @ 地址」或「连不上」。

## 4. 单文件流程（一步一步）

```
用户选文件
   │
   ▼
POST /api/start {path, model, lang, translate, translator, ...} ──► _job 置 running ──► threading.Thread(_run_job)
   │
   ▼
process_video(video)
   │
   ├─[1] extract：建临时目录，ffmpeg 抽音轨
   │      ffmpeg -i 视频 -vn -ac 1 -ar 16000 audio.wav -progress pipe:1
   │      解析 out_time_us 换算成 0-100% 的抽取进度
   │
   ├─[2] model：准备并加载 Whisper
   │      models/<名字>/model.bin 存在 → 直接用
   │      否则 hf_hub_download（默认 hf-mirror，禁用 xet）
   │      device=auto → 有 CUDA 用 cuda/float16，否则 cpu/int8
   │      _setup_cuda_dlls() 先把 pip 装的 nvidia-* DLL 目录加进搜索路径
   │      批量模式下这一步跳过（复用外部传入的 whisper_model）
   │
   ├─[3] transcribe：_transcribe_audio()
   │      CUDA 且 WHISPER_BATCH_SIZE>1 → BatchedInferencePipeline（batch_size=16）
   │        无 VAD 时按 30 秒窗生成 clip_timestamps 并行推理
   │      参数：beam_size=5、condition_on_previous_text=False、
   │            no_speech_threshold=0.6、
   │            language_detection_segments=10、language_detection_threshold=0.7
   │      vad_filter 默认 False；开 --vad 时才带 Silero 参数
   │      逐段迭代：seg.start / seg.end / seg.text / seg.no_speech_prob
   │
   ├─[4] 清洗与过滤（写文件前）
   │      sanitize_subtitle_text()：折叠连续重复字符/短语，单句截断到 200 字
   │      无 VAD 时丢弃「no_speech_prob ≥ 0.72 且时长 ≥ 10s」的幻觉句
   │      按 seg.end / duration 算百分比，逐条 emit 给前端滚动显示
   │
   ├─[5] write_srt → <视频名>.<语言>.srt
   │
   ├─[6] 判断是否需要翻译
   │      语言不是 zh 且 translate=True 且识别到内容
   │        → make_translator(provider=...) 创建翻译函数
   │        → 翻译、回填时间轴、写 <视频名>.zh.srt
   │      语言是 zh → 跳过，直接 done
   │
   └─[7] 清理临时 wav（除非 --keep-wav），返回 {lang, files}
```

进度事件（`progress(event)` 回调）字段：`phase`（`extract` / `model` / `transcribe` / `translate` / `done`）、`pct`、`msg`，以及 `lang` / `lines` / `files` 等附加信息。前端每 1 秒左右轮询 `/api/status` 渲染进度条、字幕行和下载链接。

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
   │      全部跳过 → 直接 done，不加载模型
   │
   ├─[2] 只加载一次模型 load_whisper_model()
   │      失败则整个批量任务报错退出
   │
   └─[3] 依次处理每个待处理视频
           ├─ 检查 _cancel，取消则汇报「已完成 X / 跳过 Y / 失败 Z」
           ├─ queue[i] 置 running，清空 _job.lines
           ├─ process_video(v, whisper_model=已加载的模型)
           ├─ 成功：queue[i] 置 done，累计 files
           ├─ 失败（TranslationFatalError，如余额不足/key 无效）：整个批量中止并报错
           ├─ 失败（其它异常）：queue[i] 置 error，继续下一个
           └─ 取消：queue[i] 置 cancelled，结束循环
   │
   ▼
汇总：成功 X / 跳过 Y / 失败 Z，状态 done
```

批量模式里 `_job.lines` 只保留当前视频的字幕行；`queue` 里每项保留自己的状态、语言、生成文件，前端按队列渲染每个视频的结果。

## 6. 识别引擎要点

| 点 | 现状 | 为什么 |
| --- | --- | --- |
| 推理方式 | CUDA 下用 `BatchedInferencePipeline`，`batch_size=16`，按 30 秒窗给 `clip_timestamps` | 串行 `transcribe` 吃不满显卡；批量并行实测快 3 倍左右 |
| 语言检测 | `language_detection_segments=10`、`language_detection_threshold=0.7`，取整段声音投票 | 只采样开头几句时，开头没对白就会判错语种（曾把日文判成 `nn`） |
| 上下文依赖 | `condition_on_previous_text=False` | 开着会把一次误识别滚雪球放大，导致后面大段漏句 |
| VAD | 默认关闭，`--vad` 才开 | Silero 在轻声/背景音场景会把真实人声裁掉 |
| 幻觉过滤 | 无 VAD 时丢弃 `no_speech_prob ≥ 0.72 且时长 ≥ 10s` 的段 | 静音窗里 Whisper 会编出长句 |
| 复读清洗 | `sanitize_subtitle_text()`：连续字符 ≥4 折成 3、短语 ≥4 折成 2，末尾再截到 200 字 | 复读句会撑爆翻译的 token 预算 |

## 7. 翻译引擎要点

### 7.1 两个引擎

| 引擎 | 地址 | 鉴权 | 并发默认 |
| --- | --- | --- | --- |
| `deepseek` | `https://api.deepseek.com`，模型 `deepseek-chat` | 需要 key（`.deepseek.key` 或 `DEEPSEEK_API_KEY`） | 5 |
| `local` | `settings.json` → 环境变量 → `http://127.0.0.1:1234/v1` | 不需要（随便填占位） | 1 |

本地引擎支持任何 OpenAI 兼容服务（LM Studio、vLLM、Ollama 等），地址可以是局域网里的另一台机器。
`normalize_api_base()` 会补全 `http://` 和结尾的 `/v1`；模型名留空则调用 `probe_local_service()` 自动挑第一个可用的对话模型（过滤掉 embed/rerank/whisper 这类）。

地址取值优先级：`--trans-url` → `LOCAL_TRANS_URL` → `settings.json` 的 `local_url` → 默认值；模型名同理。

### 7.2 一次翻译怎么走

```
translate(texts)
  ├─ sanitize + 去重（同一句只翻一次，翻完按原顺序展开）
  ├─ 切批：每批 ≤ TRANS_BATCH_SIZE(50) 条；
  │        本地引擎再加一条「每批 ≤ TRANS_MAX_CHARS(3000) 字符」，避免上下文塞满
  ├─ 并发：ThreadPoolExecutor，deepseek 5 路 / local 1 路
  │        （本地服务通常一次只跑一个请求，并发只是排队）
  ├─ 每批调 translate_batch()
  │    ├─ 按字数算 max_tokens（上限 deepseek 4096 / local 8192）
  │    ├─ response_format 逐级降级：json_object → json_schema → 纯文本里抠 JSON
  │    ├─ 429/5xx/超时 → 退避重试 3 次
  │    ├─ 402 余额不足 / 401 key 无效 / 本地服务连不上 → TranslationFatalError 直接中止
  │    └─ 返回条数不符 → 抛错交给上层重试
  ├─ 失败处理 translate_one_chunk()：>8 条就对半拆开重试，≤8 条逐条重试，单条失败保留原文
  └─ 熔断：唯一句 ≥20 且失败占比 >30% → 抛错，不写「假中文字幕」
```

翻译用中文提示词要求「逐条翻译、保持条数和顺序、只返回 JSON 对象 `{"translations": [...]}`」，返回内容由 `_extract_translations()` 解析（容忍代码块包裹和多余文字）。

## 8. 核心模块一览

| 文件 | 职责 |
| --- | --- |
| `video2srt.py` | 全部核心逻辑：抽音轨、模型准备与加载、批量识别、幻觉过滤、写 SRT、翻译（双引擎）、批量遍历、CLI |
| `webui.py` | Flask 服务 + 内嵌 HTML/JS 单页 + 任务线程与状态管理 + 翻译引擎/本地模型地址接口 |
| `download_model.py` | 备用：从 ModelScope 并发分块下载模型到 `./models/<名字>` |
| `set_key.py` / `set_key.cmd` | 交互式把 DeepSeek API key 写入 `.deepseek.key` |
| `requirements.txt` | Python 依赖：faster-whisper、av(<19)、flask、openai、nvidia-* |
| `run.cmd` / `start_webui.cmd` | Windows 一键入口（自动用 `.venv` 里的 Python） |
| `settings.json` | 本机设置：本地模型地址与模型名（已 gitignore） |

## 9. 配置与环境变量

| 名称 | 默认 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` | 读 `.deepseek.key` | DeepSeek key |
| `OPENAI_BASE_URL` | `https://api.deepseek.com` | DeepSeek 侧自定义地址 |
| `TRANS_MODEL` | `deepseek-chat` | DeepSeek 侧模型名 |
| `TRANS_PROVIDER` | `deepseek` | 翻译引擎：`deepseek` / `local` |
| `LOCAL_TRANS_URL` | `settings.json` → `http://127.0.0.1:1234/v1` | 本地/局域网服务地址 |
| `LOCAL_TRANS_MODEL` | 自动挑选 | 本地模型名 |
| `WHISPER_BATCH_SIZE` | 16 | 批量识别并发块数，设 1 退回串行 |
| `TRANS_BATCH_SIZE` | 50 | 每批翻译条数 |
| `TRANS_CONCURRENCY` | deepseek 5 / local 1 | 翻译并发线程数 |
| `TRANS_MAX_CHARS` | 3000（仅 local） | 每批翻译的字符上限 |

## 10. 关键设计点与已知坑

- **流式**：`transcribe` 的 segments 是生成器，边识别边写进度；`extract_audio` 读 `-progress pipe:1`，大文件不整段进内存。
- **模型复用**：单文件每次加载，批量只加载一次并通过 `whisper_model` 参数传给 `process_video`。
- **取消**：`threading.Event`，在抽取、模型加载、每段识别、每批翻译前检查。
- **失败隔离**：批量中单个视频失败（无音轨/损坏）不影响其他视频；只有「翻译硬错误」才会中止整批。
- **离线优先**：本地 `models/<名字>` 存在就不联网；下载默认 hf-mirror 并禁用 xet，避免卡死。
- **密钥不落仓库**：key 从环境变量或 `.deepseek.key` 读取，`.gitignore` 已排除；`settings.json` 同样排除。
- **显存是共享的坑**：识别模型和本地翻译模型共用一块显卡。实测 whisper 一开始识别（GPU 100%），本地模型的生成速度会从 80 t/s 掉到 1 t/s 左右；所以本地模型那边要留足显存（例如把 LM Studio 的上下文调小），跑字幕时也不要在别处同时用本地模型聊天。
