# 视频字幕生成器

本地读取视频音轨，用 [faster-whisper](https://github.com/SYSTRAN/faster-whisper) 识别并生成 SRT 字幕；
如果视频语言不是中文，再调用 DeepSeek 翻译出一份中文字幕。支持单个视频和整个文件夹批量处理，带本地 Web 界面。

---

## 功能特性

- 本地离线识别（模型在第一次使用时下载，之后不再联网）
- 支持 1GB+ 大视频：音频先由 ffmpeg 抽成 16k 单声道 wav，不把视频读入内存
- 自动识别语言；非中文时额外生成 `.zh.srt` 中文字幕
- **批量模式**：选定文件夹递归扫描所有视频，模型只加载一次常驻显存；支持跳过已有字幕、单个视频失败不影响其他
- **Web 界面**：浏览器里浏览本地磁盘选文件/文件夹，实时查看进度、识别内容与生成的字幕并下载
- 同时保留命令行用法

---

## 一、预先安装的工具

| 工具 | 用途 | 是否必需 |
| --- | --- | --- |
| Python 3.12 | 运行程序 | 必需 |
| ffmpeg | 抽取视频音轨 | 必需 |
| Git | 拉取代码（也可以直接下载 zip） | 可选 |
| NVIDIA 显卡驱动 | GPU 加速，torch 不需要装，CUDA 运行库由 pip 包提供 | 可选（没有则 CPU 运行） |

### Windows 安装方式

用 winget（Windows 10/11 自带或从 [winget 官网](https://learn.microsoft.com/windows/package-manager/winget/) 获取）：
```powershell
winget install --id Python.Python.3.12 -e
winget install --id Gyan.FFmpeg -e
winget install --id Git.Git -e
```

不使用 winget 时，也可以去官网下载安装包：
- Python：<https://www.python.org/downloads/windows/>（安装时勾选 **Add python.exe to PATH**）
- ffmpeg：<https://www.gyan.dev/ffmpeg/builds/> 下载 release 压缩包，解压后把 `bin` 目录加入系统 PATH

安装完成后**新开一个终端**验证：
```powershell
python --version      # Python 3.12.x
ffmpeg -version       # 能打印版本即可
git --version
```

### 其他系统

- macOS：`brew install python@3.12 ffmpeg git`
- Linux：`sudo apt install python3.12 python3.12-venv ffmpeg git`

> GPU 加速需要 NVIDIA 显卡驱动已安装。CUDA 的 cuBLAS / cuDNN 运行库已包含在 `requirements.txt` 中，不需要单独安装。

---

## 二、安装本项目

```powershell
cd E:\文档\coding\video-subtitle

# 1. 创建虚拟环境
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip

# 2. 安装依赖
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

依赖说明：
- `faster-whisper==1.2.1`：语音识别（内含 ctranslate2）
- `av<19`：音频解码（`av 19` 与 faster-whisper 1.2.1 不兼容，必须锁到这个版本）
- `flask`：Web 界面
- `openai`：调用 DeepSeek 的兼容接口做翻译
- `nvidia-cublas-cu12`、`nvidia-cudnn-cu12`：GPU 运行需要的 CUDA 库

### 准备模型

程序默认使用 `large-v3`，会先找项目下的 `models\large-v3\`，没有就自动从 HuggingFace 镜像下载。
如果下载慢或卡住，推荐用 ModelScope 国内源单独下载：

```powershell
.\.venv\Scripts\python.exe download_model.py large-v3        # 下载到 .\models\large-v3
```

也可以用更小的模型（速度快、准确度稍低）：`tiny`、`base`、`small`、`medium`。下载后放到 `models\<模型名>\` 即可。
一个完整的模型目录应包含：`config.json`、`preprocessor_config.json`、`model.bin`、`tokenizer.json`、`vocabulary.json`。

| 模型 | 参数量 | 说明 |
| --- | --- | --- |
| tiny | 39M | 最快，只适合试跑 |
| small | 244M | 速度与质量的折中 |
| medium | 769M | 够用 |
| large-v3 | 1.55B | 默认，最准，需要约 3GB 显存/磁盘 |

### 配置翻译（DeepSeek API Key）

翻译默认走 DeepSeek 官方接口（`https://api.deepseek.com`，模型 `deepseek-chat`）。二选一：

1. **交互式保存到本地文件**（推荐，key 不会出现在命令行里）：
   ```powershell
   .\set_key.cmd
   ```
   输入 `sk-...` 回车，key 保存在项目目录的 `.deepseek.key`（已被 `.gitignore` 忽略，不会提交）。

2. **环境变量**：
   ```powershell
   setx DEEPSEEK_API_KEY "sk-..."
   ```
   设置后新开终端生效。

如果暂时不翻译，运行时取消勾选“翻译成中文”或命令行加 `--no-translate`，不需要 key。

### 改用本地模型翻译（可选）

本机跑着 OpenAI 兼容的本地推理服务（如 LM Studio，默认地址 `http://127.0.0.1:1234/v1`）时，
可以不花 DeepSeek 的钱、直接用本地模型翻译：

- **Web 界面**：页面中部“翻译引擎”下拉框选「本地模型」，下方会出现「本地模型地址」和「模型」两个输入框，
  填好点「测试并保存」即可（地址写 `http://192.168.1.20:1234/v1` 这种局域网机器也行，不写 `/v1` 会自动补上）。
  保存后会写进项目目录的 `settings.json`（已在 `.gitignore` 里，不会提交），下次打开自动带出来。
- **命令行**：加 `--translator local`，或者设环境变量 `TRANS_PROVIDER=local` 长期生效。

地址的取值顺序是：命令行 `--trans-url` → 环境变量 `LOCAL_TRANS_URL` → `settings.json` 的 `local_url`
→ 默认 `http://127.0.0.1:1234/v1`；模型名同理（`--trans-model` → `LOCAL_TRANS_MODEL` → `settings.json` 的
`local_model`，都没填就自动挑服务里第一个可用的对话模型）。
注意本地模型第一次调用会等几十秒加载进显存，翻译速度约每秒 3 条字幕左右。

---

## 三、使用方法

### 方式一：Web 界面（推荐）

```powershell
.\start_webui.cmd
```

会弹出浏览器并打开 <http://127.0.0.1:8765>（没弹出就手动打开）。页面操作：

1. 顶部选择盘符或输入文件夹路径，点“跳转”，下方列出子文件夹和视频文件
2. **单个视频**：点列表里的某个视频文件 → 点“开始生成”
3. **整个文件夹批量**：进入目标文件夹 → 点“选定当前文件夹（批量）”，页面自动扫描并显示视频数量 → 可勾选“包含子文件夹”“跳过已有同名 .srt” → 点“开始批量生成”
4. 实时查看：总进度条、当前文件进度条、识别出的字幕行、批量队列里每个视频的状态
5. 完成后在底部“生成的字幕”列表里点“下载”，或直接到视频所在目录找 `.srt`

其他说明：
- 关闭浏览器不会影响后台任务，刷新页面会自动恢复进度显示
- 点“取消”会在当前处理节点停下，已生成的字幕会保留
- 更换模型/语言/是否翻译在页面中部选择

### 方式二：命令行

```powershell
# 单个视频
.\run.cmd "G:\视频\电影\movie.mkv"

# 整个文件夹（默认遍历子文件夹）
.\run.cmd "G:\视频\电影" --skip-existing

# 指定模型、不翻译
.\run.cmd "G:\视频\movie.mkv" --model medium --no-translate

# 指定语言、输出到其他目录、只用当前层不递归
.\run.cmd "G:\视频\电影" --lang en -o "D:\字幕" --no-recursive
```

也可以用 Python 直接运行：`.\.venv\Scripts\python.exe video2srt.py <路径> [参数]`。

参数说明：

| 参数 | 说明 |
| --- | --- |
| `input` | 视频文件或文件夹路径（必填） |
| `-o, --outdir` | 字幕输出目录，默认放在视频旁边 |
| `--model` | 模型：`tiny`/`base`/`small`/`medium`/`large-v3`，默认 `large-v3` |
| `--device` | `auto`（默认）/`cuda`/`cpu` |
| `--compute-type` | 计算精度，GPU 默认 `float16`，CPU 默认 `int8` |
| `--lang` | 强制语言代码如 `en`、`ja`、`zh`，默认自动检测 |
| `--no-translate` | 非中文也不翻译 |
| `--translator` | 翻译引擎：`deepseek`（默认）/`local`（本地模型） |
| `--trans-model` | 覆盖翻译模型名（本地留空则自动选择） |
| `--trans-url` | 覆盖翻译服务地址 |
| `--keep-wav` | 保留抽出的 wav 音频 |
| `--no-recursive` | 输入是文件夹时只处理当前层 |
| `--skip-existing` | 已有同名 `.srt` 时跳过 |

### 输出文件

对视频 `movie.mkv`（识别为英文）会在同目录生成：

- `movie.en.srt` — 原文字幕
- `movie.zh.srt` — 中文翻译字幕

如果原语言就是中文，只生成 `movie.zh.srt`，不翻译。

---

## 四、配置参考

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 读 `.deepseek.key` | 翻译用 DeepSeek key |
| `OPENAI_API_KEY` | — | 上面没配时的备选 key |
| `OPENAI_BASE_URL` | `https://api.deepseek.com` | 换成其他 OpenAI 兼容接口时设置 |
| `TRANS_MODEL` | `deepseek-chat` | 翻译模型名 |
| `TRANS_PROVIDER` | `deepseek` | 翻译引擎：`deepseek` 云端 / `local` 本地模型 |
| `LOCAL_TRANS_URL` | `http://127.0.0.1:1234/v1` | 本地推理服务地址 |
| `LOCAL_TRANS_MODEL` | 自动选择 | 本地模型名，留空则自动挑已加载的对话模型 |
| `HF_ENDPOINT` | `https://hf-mirror.com` | 下载 Whisper 模型用的镜像，可改为官方 `https://huggingface.co` |
| `HF_HUB_DISABLE_XET` | `1` | 禁用 xet 分块下载（本机会卡住），一般不用改 |

### 目录说明

```
video-subtitle/
├── video2srt.py         主程序：识别、翻译、单个/批量处理
├── webui.py             Web 界面（Flask）
├── download_model.py    从 ModelScope 下载模型的辅助脚本
├── set_key.py           交互式保存 DeepSeek key
├── run.cmd              命令行启动脚本
├── start_webui.cmd      Web 界面启动脚本
├── set_key.cmd          保存 key 脚本
├── requirements.txt     依赖
├── models/              模型目录（不提交 git）
├── .deepseek.key        本地 API key 文件（不提交 git）
├── settings.json        本机设置：本地模型地址与模型名（不提交 git）
└── .venv/               虚拟环境（不提交 git）
```

---

## 五、常见问题

**Q：端口 8765 被占用？**
改 `webui.py` 顶部的 `PORT`，或者先关掉占用端口的旧进程。

**Q：提示 `ffmpeg 抽音频失败`？**
先确认终端里 `ffmpeg -version` 有输出；如果是文件本身报错 `Output file does not contain any stream`，说明视频没有音轨；`moov atom not found` 说明文件不完整。

**Q：模型一直卡在“加载模型”不动？**
多半是下载卡住。关掉任务，用 `download_model.py large-v3` 从 ModelScope 下载到 `models\large-v3`，再重试。

**Q：翻译报错或跳过？**
检查 `.deepseek.key` 是否存在、key 是否有效；或先不翻译（勾选/参数 `--no-translate`）。

**Q：CPU 太慢？**
换 `--model small` 或 `medium`，`large-v3` 在 CPU 上会非常耗时。

**Q：结果不准确？**
默认 `large-v3` 已是准确度最高的档位；确认视频有清晰人声，必要时用 `--lang` 强制语言。

---

## 说明

模型与翻译服务均由第三方提供，生成的字幕质量受模型与音频清晰度影响，重要用途请人工校对。
