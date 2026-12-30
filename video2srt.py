#!/usr/bin/env python3
"""video2srt.py — 视频音轨识别生成字幕，非中文时额外生成中文字幕。

命令行用法:
    python video2srt.py "D:\\videos\\movie.mkv"
    python video2srt.py movie.mkv --model medium --no-translate

也可以被 webui.py 导入，通过 process_video() 调用并接收进度回调。
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path


VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv",
    ".webm", ".m4v", ".ts", ".mpg", ".mpeg", ".rmvb",
}


class Cancelled(Exception):
    """用户取消了任务。"""


class TranslationFatalError(RuntimeError):
    """翻译接口不可恢复的错误（如余额不足 402、API Key 无效 401）。"""


_RE_REPEAT_CHAR = re.compile(r"(.)\1{3,}")
_RE_REPEAT_PHRASE = re.compile(r"(.{2,30}?)\1{3,}")


def sanitize_subtitle_text(text: str, max_len: int = 200) -> str:
    """折叠 Whisper 幻觉产生的超长复读文本（如几百个连续重复字符或死循环短语），防止撑爆翻译 token。"""
    s = (text or "").strip()
    if not s:
        return ""
    # 1) 单字符连续重复 >=4 次折叠成 3 次（保留省略号 ... 等正常表达）
    s = _RE_REPEAT_CHAR.sub(r"\1\1\1", s)
    # 2) 短语连续重复 >=4 次折叠成 2 次（循环跑最多 3 轮处理嵌套复读）
    for _ in range(3):
        ns = _RE_REPEAT_PHRASE.sub(r"\1\1", s)
        if ns == s:
            break
        s = ns
    # 3) 再次折叠可能因短语折叠合并出的连续单字符
    s = _RE_REPEAT_CHAR.sub(r"\1\1\1", s)
    if max_len and len(s) > max_len:
        s = s[:max_len].rstrip() + "…"
    return s


def find_videos(folder, recursive=True):
    """遍历文件夹返回所有视频路径（按路径排序），跳过隐藏目录。"""
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise RuntimeError(f"不是有效文件夹: {root}")
    out = []
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "$")))
            for fn in sorted(filenames, key=str.lower):
                p = Path(dirpath) / fn
                if p.suffix.lower() in VIDEO_EXTS:
                    out.append(p)
    else:
        for entry in sorted(root.iterdir(), key=lambda x: x.name.lower()):
            if entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                out.append(entry)
    return out


def has_existing_srt(video: Path, outdir: Path = None) -> bool:
    """检查视频是否已生成过同名 .srt（安全处理文件名里的 [] 等特殊字符）。"""
    d = outdir or video.parent
    if not d.is_dir():
        return False
    prefix = video.stem + "."
    exact = video.stem + ".srt"
    try:
        for entry in d.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name == exact or (name.startswith(prefix) and entry.suffix.lower() == ".srt"):
                return True
    except OSError:
        return False
    return False


def fmt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(path: Path, items):
    with open(path, "w", encoding="utf-8") as f:
        for i, (start, end, text) in enumerate(items, 1):
            f.write(f"{i}\n{fmt_ts(start)} --> {fmt_ts(end)}\n{text.strip()}\n\n")


def _probe_duration(video: Path) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(video)],
            capture_output=True, text=True,
        )
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def extract_audio(video: Path, wav: Path, on_pct=None):
    """ffmpeg 抽 16k 单声道 wav；on_pct(0-100) 报告进度。"""
    dur = _probe_duration(video)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-nostdin", "-i", str(video),
        "-vn", "-ac", "1", "-ar", "16000", "-f", "wav",
        "-progress", "pipe:1", "-nostats", str(wav),
    ]
    err_file = Path(tempfile.gettempdir()) / f"v2s_ffmpeg_{os.getpid()}_{wav.stat().st_ino if wav.exists() else 0}.log"
    with open(err_file, "w", encoding="utf-8", errors="replace") as ef:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=ef,
                             text=True, encoding="utf-8", errors="replace")
        for line in p.stdout:
            line = line.strip()
            if line.startswith("out_time_us=") and dur > 0:
                try:
                    t = int(line.split("=", 1)[1]) / 1e6
                    if on_pct:
                        on_pct(max(0.0, min(99.9, t / dur * 100)))
                except ValueError:
                    pass
        p.wait()
    if p.returncode != 0:
        detail = err_file.read_text(encoding="utf-8", errors="replace")[-500:]
        try:
            err_file.unlink()
        except OSError:
            pass
        raise RuntimeError(f"ffmpeg 抽音频失败: {detail.strip()}")
    try:
        err_file.unlink()
    except OSError:
        pass
    if on_pct:
        on_pct(100.0)


MODEL_REPOS = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v2": "Systran/faster-whisper-large-v2",
    "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
}
MODEL_FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.json"]
# 国内默认走 hf-mirror；想用官方源设环境变量 HF_ENDPOINT=https://huggingface.co
DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"


MODEL_DIR = Path(__file__).resolve().parent / "models"


def _ensure_model(model_name, on_pct=None, cancel=None):
    """返回可传给 WhisperModel 的模型路径。

    优先用项目下 models/<名字>/ 的本地目录（curl 下载好的），没有再走 hf_hub_download。
    """
    local = MODEL_DIR / model_name
    if (local / "model.bin").exists():
        if on_pct:
            on_pct(100)
        return str(local)
    repo = MODEL_REPOS.get(model_name)
    if not repo:
        return model_name  # 也允许传本地目录或 HF repo id
    if os.getenv("HF_ENDPOINT") is None:
        os.environ["HF_ENDPOINT"] = DEFAULT_HF_ENDPOINT
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # xet 分块下载器在本机会卡住，走普通下载
    try:
        from huggingface_hub import hf_hub_download, snapshot_download
    except ImportError:
        return model_name

    from tqdm.auto import tqdm as _tqdm

    last = {"pct": -1}

    def tick(p):
        if on_pct and p - last["pct"] >= 0.5:
            last["pct"] = p
            on_pct(p)

    class _Prog(_tqdm):
        """真的 tqdm，额外把进度换算成总下载百分比回调出去。"""
        def __init__(self, *a, **k):
            self._base = k.pop("_base", 0)
            self._total_all = k.pop("_total_all", 1)
            super().__init__(*a, **k)

        def update(self, n=1):
            r = super().update(n)
            if self._total_all:
                tick((self._base + self.n) / self._total_all * 100)
            return r

    try:
        from huggingface_hub import HfApi

        info = HfApi().model_info(repo, files_metadata=True)
        sizes = {s.rfilename: (s.size or 0) for s in (info.siblings or [])}
        total = sum(sizes.get(f, 0) for f in MODEL_FILES) or 1
        done = 0
        path = None
        for f in MODEL_FILES:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            fs = sizes.get(f, 0)
            if not fs:
                continue
            base = done

            def _mk(*a, **k):
                k["_base"] = base
                k["_total_all"] = total
                return _Prog(*a, **k)

            path = hf_hub_download(repo_id=repo, filename=f, tqdm_class=_mk)
            done += fs
        if path:
            return str(Path(path).parent)
    except Cancelled:
        raise
    except Exception as e:
        print(f"[warn] 分文件下载失败，退回 snapshot_download: {e}", file=sys.stderr)

    if cancel is not None and cancel.is_set():
        raise Cancelled()
    d = snapshot_download(repo_id=repo)
    if on_pct:
        on_pct(100)
    return d


def _load_api_key() -> str:
    """按优先级取翻译 API key：环境变量 -> 脚本目录下的 .deepseek.key 文件。"""
    for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        v = os.getenv(name)
        if v and v.strip():
            return v.strip()
    key_file = Path(__file__).resolve().parent / ".deepseek.key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    return ""


TRANS_PROVIDERS = ("deepseek", "local")
DEFAULT_LOCAL_URL = "http://127.0.0.1:1234/v1"
SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"


def load_settings() -> dict:
    """读项目目录下的 settings.json（界面里填的本地模型地址等存在这儿）。"""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(**kw) -> dict:
    """把设置合并写回 settings.json。"""
    data = load_settings()
    data.update({k: v for k, v in kw.items() if v is not None})
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def normalize_api_base(url: str) -> str:
    """补全协议和结尾的 /v1，这样只填 192.168.1.10:1234 也能用。"""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "http://" + u
    if not re.search(r"/v\d+$", u, re.I):
        u += "/v1"
    return u


def probe_local_service(base_url=None, model=None) -> dict:
    """探测 OpenAI 兼容服务是否可用，顺便列出模型。"""
    import urllib.request

    url = normalize_api_base(base_url or os.getenv("LOCAL_TRANS_URL") or load_settings().get("local_url") or DEFAULT_LOCAL_URL)
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
    except Exception as e:
        return {"ok": False, "url": url, "models": [], "model": "", "error": f"{type(e).__name__}: {e}"}
    ids = [m.get("id") for m in data.get("data", []) if m.get("id")]
    chat = [i for i in ids if not any(k in i.lower() for k in ("embed", "rerank", "whisper"))]
    usable = chat or ids
    if model and model in ids:
        picked = model
    else:
        picked = ([i for i in usable if "qwen" in i.lower()] or usable or [""])[0]
    return {"ok": True, "url": url, "models": usable, "model": picked, "error": ""}


def _pick_local_model(base_url):
    """向本地推理服务要一份模型列表，挑一个可用的对话模型。"""
    return probe_local_service(base_url).get("model", "")


def _extract_translations(content):
    """从模型返回里取出 translations 数组，容忍多余文字或 ``` 代码块包裹。"""
    txt = (content or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z]*\n?", "", txt)
        txt = re.sub(r"\n?```$", "", txt).strip()
    try:
        return json.loads(txt)["translations"]
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if not m:
            raise ValueError(f"返回内容不是 JSON: {txt[:120]}")
        return json.loads(m.group(0))["translations"]


def make_translator(model=None, base_url=None, api_key=None, provider=None):
    from openai import OpenAI

    provider = (provider or os.getenv("TRANS_PROVIDER") or "deepseek").strip().lower()
    if provider not in TRANS_PROVIDERS:
        raise RuntimeError(f"不支持的翻译引擎: {provider}（可选 {' / '.join(TRANS_PROVIDERS)}）")

    if provider == "local":
        # 本地/局域网推理服务（LM Studio、vLLM、Ollama 等 OpenAI 兼容接口），不需要 API key
        cfg = load_settings()
        base_url = normalize_api_base(
            base_url or os.getenv("LOCAL_TRANS_URL") or cfg.get("local_url") or DEFAULT_LOCAL_URL
        )
        model = (
            model
            or os.getenv("LOCAL_TRANS_MODEL")
            or cfg.get("local_model")
            or _pick_local_model(base_url)
        )
        if not model:
            raise TranslationFatalError(
                f"连不上本地模型服务 {base_url}：请确认服务已启动，或到界面里改一下地址"
            )
        api_key = api_key or "local"
        label = "本地模型"
    else:
        api_key = api_key or _load_api_key()
        if not api_key:
            raise RuntimeError(
                "翻译需要 DeepSeek API key：先运行 set_key.cmd 保存到 .deepseek.key，"
                "或设置环境变量 DEEPSEEK_API_KEY；也可以在界面里改用本地模型，或取消勾选“翻译成中文”。"
            )
        # 默认走 DeepSeek（改回其他 OpenAI 兼容服务时设 OPENAI_BASE_URL / TRANS_MODEL 即可）
        base_url = base_url or os.getenv("OPENAI_BASE_URL") or "https://api.deepseek.com"
        model = model or os.getenv("TRANS_MODEL") or "deepseek-chat"
        label = "DeepSeek"

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=300 if provider == "local" else 120)
    system = (
        "你是专业字幕翻译。把用户给出的 JSON 数组中每条字幕逐条翻译成自然、口语化的简体中文。"
        "必须保持条数和顺序完全一致，不要合并、拆分或增删条目，不要加解释。"
        '只返回 JSON 对象：{"translations": ["...", ...]}'
    )

    # 部分本地模型不支持 json_object，退而求其次用 json_schema，再不行就纯文本里抠 JSON
    response_format = {"type": "json_object"}
    json_schema_fmt = {
        "type": "json_schema",
        "json_schema": {
            "name": "translations",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"translations": {"type": "array", "items": {"type": "string"}}},
                "required": ["translations"],
                "additionalProperties": False,
            },
        },
    }

    def _is_fatal_api_err(exc) -> str:
        status = getattr(exc, "status_code", None)
        msg = str(exc)
        low = msg.lower()
        name = type(exc).__name__
        if provider == "local" and (name in ("APIConnectionError", "ConnectError") or "connection" in low):
            return f"连不上本地模型服务 {base_url}，请确认本地推理软件已启动 ({msg})"
        if status == 402 or "insufficient balance" in low or "402" in low and "balance" in low:
            return f"{label} 账户余额不足，请充值后重试 ({msg})"
        if provider == "deepseek" and (status in (401, 403) or "invalid_api_key" in low or "authentication" in low):
            return f"{label} API Key 无效或无权限，请检查 .deepseek.key ({msg})"
        return ""

    def _is_transient_api_err(exc) -> bool:
        status = getattr(exc, "status_code", None)
        if status in (429, 500, 502, 503, 504):
            return True
        name = type(exc).__name__
        return name in ("RateLimitError", "APITimeoutError", "APIConnectionError", "InternalServerError")

    def translate_batch(batch):
        nonlocal response_format
        # 按当前批次字数动态限制输出上限，避免个别异常句触发模型无限复读烧满 token 上限
        est_chars = sum(len(x) for x in batch)
        cap = 8192 if provider == "local" else 4096  # 本地模型带思考段落，给宽一点
        max_tokens = min(cap, max(256, int(est_chars * 2.5 + len(batch) * 14 + 128)))
        last_err = None
        for attempt in range(3):
            try:
                kw = {"response_format": response_format} if response_format else {}
                resp = client.chat.completions.create(
                    model=model,
                    temperature=0.2,
                    max_tokens=max_tokens,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": json.dumps(batch, ensure_ascii=False)},
                    ],
                    **kw,
                )
                choice = resp.choices[0]
                content = choice.message.content or ""
                if choice.finish_reason == "length":
                    raise ValueError(f"输出达到 max_tokens({max_tokens}) 上限被截断")
                arr = _extract_translations(content)
                if len(arr) != len(batch):
                    raise ValueError(f"条数不匹配: {len(arr)} != {len(batch)}")
                return [str(x).strip() for x in arr]
            except Exception as e:
                low = f"{e} {getattr(e, 'body', '')}".lower()
                if response_format and "response_format" in low:
                    # 当前服务不支持这种 JSON 约束，自动换下一种
                    response_format = json_schema_fmt if response_format.get("type") == "json_object" else None
                    continue
                fatal = _is_fatal_api_err(e)
                if fatal:
                    raise TranslationFatalError(fatal) from e
                last_err = e
                if _is_transient_api_err(e) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
        raise last_err

    def translate_one_chunk(batch, cancel, stats):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        try:
            return translate_batch(batch)
        except (Cancelled, TranslationFatalError):
            raise
        except Exception as e:
            print(f"[warn] 批量翻译失败，拆分重试 ({len(batch)}条): {e}", file=sys.stderr)
            # 先折半拆分，避免一条异常句子把整批 50 条都退成 50 次单条请求
            if len(batch) > 8:
                mid = len(batch) // 2
                return (
                    translate_one_chunk(batch[:mid], cancel, stats)
                    + translate_one_chunk(batch[mid:], cancel, stats)
                )
            out = []
            for t in batch:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                try:
                    out.extend(translate_batch([t]))
                except (Cancelled, TranslationFatalError):
                    raise
                except Exception as e2:
                    print(f"[warn] 单条翻译失败，保留原文: {e2}", file=sys.stderr)
                    stats["fallback"] += 1
                    out.append(t)
            return out

    def translate(texts, on_pct=None, cancel=None):
        if not texts:
            return []
        # 1) 翻译前清洗并去重：折叠超长复读幻觉句，大量重复短句只翻一次
        cleaned = [sanitize_subtitle_text(t) for t in texts]
        uniq_texts = []
        idx_map = {}
        for t in cleaned:
            if t not in idx_map:
                idx_map[t] = len(uniq_texts)
                uniq_texts.append(t)

        batch_size = max(1, int(os.getenv("TRANS_BATCH_SIZE", "50")))
        # 本地服务通常一次只跑一个请求，并发只会排队等，默认串行
        default_workers = "1" if provider == "local" else "5"
        workers = max(1, int(os.getenv("TRANS_CONCURRENCY", default_workers)))
        # 本地模型上下文有限，按字数再切一刀，避免一条请求塞太满拖慢整体
        max_chars = int(os.getenv("TRANS_MAX_CHARS", "3000")) if provider == "local" else 0
        chunks, cur, cur_chars = [], [], 0
        for t in uniq_texts:
            if cur and (len(cur) >= batch_size or (max_chars and cur_chars + len(t) > max_chars)):
                chunks.append(cur)
                cur, cur_chars = [], 0
            cur.append(t)
            cur_chars += len(t)
        if cur:
            chunks.append(cur)
        results = [None] * len(chunks)
        total_uniq = len(uniq_texts)
        done_uniq = 0
        stats = {"fallback": 0}

        if len(chunks) == 1 or workers == 1:
            for ci, ch in enumerate(chunks):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                results[ci] = translate_one_chunk(ch, cancel, stats)
                done_uniq += len(ch)
                if on_pct:
                    on_pct(min(100.0, done_uniq / max(1, total_uniq) * 100))
                print(f"翻译进度 {done_uniq}/{total_uniq} (原 {len(texts)} 条)", file=sys.stderr)
        else:
            with cf.ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as ex:
                fut_to_idx = {
                    ex.submit(translate_one_chunk, ch, cancel, stats): (ci, len(ch))
                    for ci, ch in enumerate(chunks)
                }
                try:
                    for fut in cf.as_completed(fut_to_idx):
                        ci, cnt = fut_to_idx[fut]
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        results[ci] = fut.result()
                        done_uniq += cnt
                        if on_pct:
                            on_pct(min(100.0, done_uniq / max(1, total_uniq) * 100))
                        print(f"翻译进度 {done_uniq}/{total_uniq} (原 {len(texts)} 条)", file=sys.stderr)
                except Exception:
                    for f2 in fut_to_idx:
                        f2.cancel()
                    raise

        # 熔断保护：避免大面积失败时默默写出全是原文的假 .zh.srt
        if total_uniq >= 20 and stats["fallback"] / total_uniq > 0.3:
            raise RuntimeError(
                f"翻译失败比例过高 ({stats['fallback']}/{total_uniq})，已放弃写入中文字幕，请检查 DeepSeek 服务或余额"
            )

        flat_uniq = [x for part in results for x in part]
        return [flat_uniq[idx_map[t]] for t in cleaned]

    return translate


def _setup_cuda_dlls():
    """Windows: 把 pip 装的 nvidia-* 运行时 DLL 目录加入搜索路径。"""
    if os.name != "nt":
        return
    try:
        import site

        for sp in site.getsitepackages():
            root = Path(sp) / "nvidia"
            if not root.is_dir():
                continue
            for bin_dir in root.glob("*/bin"):
                s = str(bin_dir)
                if s not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
                os.add_dll_directory(s)
    except Exception as e:
        print(f"[warn] 加载 CUDA DLL 目录失败: {e}", file=sys.stderr)


def _has_cuda() -> bool:
    _setup_cuda_dlls()
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def load_whisper_model(model="large-v3", device="auto", compute_type=None, progress=None, cancel=None):
    """准备并加载 WhisperModel，可在批量处理多个视频时复用同一个实例。"""
    from faster_whisper import WhisperModel

    def emit(pct, msg):
        if progress:
            progress({"phase": "model", "pct": round(float(pct), 1), "msg": msg})

    device = device or "auto"
    if device == "auto":
        device = "cuda" if _has_cuda() else "cpu"
    if device == "cuda":
        _setup_cuda_dlls()
    ctype = compute_type or ("float16" if device == "cuda" else "int8")
    emit(0, f"准备模型 {model}...")
    local_model = _ensure_model(
        model,
        on_pct=lambda p: emit(p, f"下载模型 {model}... {p:.0f}%"),
        cancel=cancel,
    )
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    emit(100, f"加载模型 {model} ({device}/{ctype})...")
    whisper = WhisperModel(local_model, device=device, compute_type=ctype)
    emit(100, "模型已加载")
    return whisper


def _wav_duration(wav: Path) -> float:
    try:
        with wave.open(str(wav), "rb") as wf:
            return wf.getnframes() / float(wf.getframerate())
    except Exception:
        return 0.0


def _transcribe_audio(whisper, wav: Path, video: Path, lang=None, vad_filter=False):
    """封装 Whisper 推理：CUDA 下用 BatchedInferencePipeline 并行吃满显存，提速约 3 倍。"""
    batch_size = int(os.getenv("WHISPER_BATCH_SIZE", "16"))
    use_batched = batch_size > 1 and getattr(whisper.model, "device", "cpu") == "cuda"
    if use_batched:
        try:
            from faster_whisper import BatchedInferencePipeline

            dur = _wav_duration(wav) or _probe_duration(video) or 0.0
            kw = dict(
                language=lang,
                beam_size=5,
                batch_size=batch_size,
                condition_on_previous_text=False,
                no_speech_threshold=0.6,
                without_timestamps=False,
                language_detection_segments=10,
                language_detection_threshold=0.7,
            )
            if vad_filter:
                kw["vad_filter"] = True
                kw["vad_parameters"] = {
                    "threshold": 0.3,
                    "min_silence_duration_ms": 300,
                    "speech_pad_ms": 400,
                }
            elif dur > 0:
                # 无 VAD 时按 30 秒窗切分，交给 BatchedInferencePipeline 并发推理，避免漏句又吃满 GPU
                n = int((dur + 29.999) // 30)
                kw["vad_filter"] = False
                kw["clip_timestamps"] = [
                    {"start": i * 30.0, "end": min(dur, (i + 1) * 30.0)}
                    for i in range(max(1, n))
                ]
            else:
                use_batched = False
            if use_batched:
                pipeline = BatchedInferencePipeline(model=whisper)
                return pipeline.transcribe(str(wav), **kw)
        except Exception as e:
            print(f"[warn] Batched 推理初始化失败，回退普通推理: {e}", file=sys.stderr)

    kw = dict(
        language=lang,
        beam_size=5,
        condition_on_previous_text=False,
        no_speech_threshold=0.6,
        vad_filter=bool(vad_filter),
        language_detection_segments=10,
        language_detection_threshold=0.7,
    )
    if vad_filter:
        kw["vad_parameters"] = {
            "threshold": 0.3,
            "min_silence_duration_ms": 300,
            "speech_pad_ms": 400,
        }
    return whisper.transcribe(str(wav), **kw)


def process_video(
    video,
    outdir=None,
    model="large-v3",
    device="auto",
    compute_type=None,
    lang=None,
    translate=True,
    keep_wav=False,
    vad_filter=False,
    progress=None,
    cancel=None,
    whisper_model=None,
    trans_provider=None,
    trans_model=None,
    trans_url=None,
):
    """识别视频音轨生成字幕；非中文且 translate=True 时再生成 .zh.srt。

    whisper_model: 已加载的 WhisperModel，批量模式传入可避免每个视频反复加载显存。
    progress(event: dict) 回调，event 字段:
      phase: extract | model | transcribe | translate | done
      pct:   当前阶段 0-100
      msg:   给人看的一句话
      lang / text / lines / files 等附加信息
    cancel: threading.Event，置位后在下一个检查点抛出 Cancelled。
    返回 {"lang": 语言, "files": [生成的 srt 路径...]}。
    """
    video = Path(video).expanduser().resolve()
    if not video.exists():
        raise RuntimeError(f"找不到文件: {video}")
    outdir = Path(outdir).expanduser().resolve() if outdir else video.parent
    outdir.mkdir(parents=True, exist_ok=True)

    def emit(phase, pct, msg, **extra):
        if progress:
            progress({"phase": phase, "pct": round(float(pct), 1), "msg": msg, **extra})

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    files = []
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "audio.wav"
        emit("extract", 0, "抽取音轨...")
        extract_audio(video, wav, on_pct=lambda p: emit("extract", p, "抽取音轨..."))
        check_cancel()

        if whisper_model is not None:
            whisper = whisper_model
            emit("model", 100, "复用已加载模型")
        else:
            whisper = load_whisper_model(
                model=model, device=device, compute_type=compute_type,
                progress=progress, cancel=cancel,
            )
        check_cancel()

        emit("transcribe", 0, "识别语音...")
        segments, info = _transcribe_audio(whisper, wav, video, lang=lang, vad_filter=vad_filter)
        src_lang = info.language
        duration = info.duration or _wav_duration(wav) or _probe_duration(video) or 0.0
        emit("transcribe", 0, f"检测语言: {src_lang} (置信度 {info.language_probability:.2f})",
             lang=src_lang)

        items = []
        lines = []
        for seg in segments:
            check_cancel()
            text = sanitize_subtitle_text(seg.text)
            pct = (seg.end / duration * 100) if duration > 0 else 0
            # 无 VAD 时 Whisper 会在纯静音/背景音 30 秒窗里吐出高 no_speech_prob 的幻觉句，按置信度过滤
            no_sp = getattr(seg, "no_speech_prob", 0.0) or 0.0
            if text and not (not vad_filter and no_sp >= 0.72 and (seg.end - seg.start) >= 10.0):
                items.append((seg.start, seg.end, text))
                lines.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text})
                emit("transcribe", min(99.9, pct), f"[{fmt_ts(seg.start)}] {text}",
                     lines=lines, lang=src_lang)
            else:
                emit("transcribe", min(99.9, pct), "", lang=src_lang)
        emit("transcribe", 100, f"识别完成，共 {len(items)} 条字幕", lines=lines, lang=src_lang)

        src_srt = outdir / f"{video.stem}.{src_lang}.srt"
        write_srt(src_srt, items)
        files.append(str(src_srt))
        emit("done", 0, f"已生成: {src_srt.name}", files=files, lang=src_lang)

        if not src_lang.startswith("zh") and translate and items:
            emit("translate", 0, "翻译成中文...", lines=lines, lang=src_lang)
            translate_fn = make_translator(model=trans_model, base_url=trans_url, provider=trans_provider)
            zh = translate_fn(
                [t for _, _, t in items],
                on_pct=lambda p: emit("translate", p, "翻译成中文...", lang=src_lang),
                cancel=cancel,
            )
            check_cancel()
            zh_items = [(s, e, z) for (s, e, _), z in zip(items, zh)]
            zh_srt = outdir / f"{video.stem}.zh.srt"
            write_srt(zh_srt, zh_items)
            files.append(str(zh_srt))
            emit("done", 100, f"已生成: {zh_srt.name}", files=files, lang=src_lang,
                 zh_lines=[{"start": round(s, 2), "end": round(e, 2), "text": z}
                           for s, e, z in zh_items])
        elif src_lang.startswith("zh"):
            emit("done", 100, "原文已是中文，跳过翻译", files=files, lang=src_lang)
        else:
            emit("done", 100, "已跳过翻译", files=files, lang=src_lang)

        if keep_wav:
            import shutil

            kept = outdir / (video.stem + ".wav")
            shutil.copyfile(wav, kept)

    return {"lang": src_lang, "files": files}


def main():
    ap = argparse.ArgumentParser(description="视频音轨识别生成字幕（支持单文件或整个文件夹，非中文自动翻译一份中文）")
    ap.add_argument("input", help="视频文件或包含视频的文件夹")
    ap.add_argument("-o", "--outdir", default=None, help="字幕输出目录，默认与各视频同目录")
    ap.add_argument("--model", default="large-v3", help="whisper 模型: tiny/base/small/medium/large-v3")
    ap.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    ap.add_argument("--compute-type", default=None, help="cpu 默认 int8，cuda 默认 float16")
    ap.add_argument("--lang", default=None, help="强制语言（如 en/ja/zh），默认自动检测")
    ap.add_argument("--no-translate", action="store_true", help="即使不是中文也不翻译")
    ap.add_argument("--translator", default=None, choices=["deepseek", "local"],
                    help="翻译引擎: deepseek（云端）或 local（本地推理服务），默认用环境变量 TRANS_PROVIDER 或 deepseek")
    ap.add_argument("--trans-model", default=None, help="覆盖翻译模型名（本地默认自动挑选已加载的模型）")
    ap.add_argument("--trans-url", default=None, help="覆盖翻译服务地址，本地默认 http://127.0.0.1:1234/v1")
    ap.add_argument("--keep-wav", action="store_true", help="保留抽出的 wav 音频")
    ap.add_argument("--no-recursive", action="store_true", help="输入为文件夹时，不遍历子文件夹")
    ap.add_argument("--skip-existing", action="store_true", help="已有同名 .srt 时跳过")
    ap.add_argument("--vad", action="store_true", help="启用 Silero VAD 静音裁剪（轻声/背景音场景可能漏句，默认关闭）")
    args = ap.parse_args()

    def on_progress(ev):
        msg = ev.get("msg")
        if msg:
            print(f"[{ev['phase']} {ev['pct']:.0f}%] {msg}" if ev["phase"] != "transcribe"
                  else msg, file=sys.stderr)

    target = Path(args.input).expanduser().resolve()
    if target.is_dir():
        videos = find_videos(target, recursive=not args.no_recursive)
        if not videos:
            sys.exit(f"文件夹里没有找到视频: {target}")
        print(f"共找到 {len(videos)} 个视频，加载模型 {args.model}...", file=sys.stderr)
        whisper = load_whisper_model(
            model=args.model, device=args.device, compute_type=args.compute_type,
            progress=on_progress,
        )
        ok = skipped = failed = 0
        out_path = Path(args.outdir).expanduser().resolve() if args.outdir else None
        for idx, v in enumerate(videos, 1):
            print(f"\n=== [{idx}/{len(videos)}] {v.name} ===", file=sys.stderr)
            if args.skip_existing and has_existing_srt(v, out_path):
                print("已有字幕，跳过", file=sys.stderr)
                skipped += 1
                continue
            try:
                res = process_video(
                    v,
                    outdir=args.outdir,
                    model=args.model,
                    device=args.device,
                    compute_type=args.compute_type,
                    lang=args.lang,
                    translate=not args.no_translate,
                    keep_wav=args.keep_wav,
                    vad_filter=args.vad,
                    progress=on_progress,
                    whisper_model=whisper,
                    trans_provider=args.translator,
                    trans_model=args.trans_model,
                    trans_url=args.trans_url,
                )
                ok += 1
                for f in res["files"]:
                    print(f"已生成: {f}")
            except TranslationFatalError as e:
                failed += 1
                print(f"[fatal] {v.name} 翻译中止，停止后续批量任务: {e}", file=sys.stderr)
                break
            except Exception as e:
                failed += 1
                print(f"[error] {v.name} 处理失败: {e}", file=sys.stderr)
        print(f"\n批量完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
        return

    try:
        res = process_video(
            args.input,
            outdir=args.outdir,
            model=args.model,
            device=args.device,
            compute_type=args.compute_type,
            lang=args.lang,
            translate=not args.no_translate,
            keep_wav=args.keep_wav,
            vad_filter=args.vad,
            progress=on_progress,
            trans_provider=args.translator,
            trans_model=args.trans_model,
            trans_url=args.trans_url,
        )
    except RuntimeError as e:
        sys.exit(str(e))
    for f in res["files"]:
        print(f"已生成: {f}")


if __name__ == "__main__":
    main()
