#!/usr/bin/env python3
"""webui.py — 视频字幕生成器的本地 Web 界面。

启动:
    .venv\\Scripts\\python.exe webui.py
然后浏览器打开 http://127.0.0.1:8765

功能:
- 服务端浏览本地文件夹挑选单个视频，或直接选定整个文件夹批量处理（1GB+ 视频不用上传）
- 批量模式下复用显存中的 Whisper 模型，支持包含子目录、跳过已有字幕、单文件失败继续
- 实时显示总进度、当前文件进度与已识别字幕行，支持取消与下载 .srt
"""
import os
import threading
import time
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, request, send_file

import video2srt

APP_DIR = Path(__file__).resolve().parent
HOST, PORT = "127.0.0.1", 8765
VIDEO_EXTS = video2srt.VIDEO_EXTS

app = Flask(__name__)
_lock = threading.Lock()
_job = {"state": "idle"}  # 当前任务状态（单任务 / 批量任务）
_JOB_STATE = {"last_dir": None}  # 文件浏览器上次浏览的目录
_cancel = threading.Event()
_thread = None


def _set_job(**kw):
    with _lock:
        _job.update(kw)


def _get_job():
    with _lock:
        # 浅拷贝足够；queue 列表里的 dict 复制一下避免迭代竞争
        snap = dict(_job)
        if "queue" in snap and snap["queue"] is not None:
            snap["queue"] = [dict(x) for x in snap["queue"]]
        if "files" in snap and snap["files"] is not None:
            snap["files"] = list(snap["files"])
        if "lines" in snap and snap["lines"] is not None:
            snap["lines"] = list(snap["lines"])
        return snap


def _progress_single(ev):
    with _lock:
        for k, v in ev.items():
            if k == "lines":
                _job["lines"] = v
            elif k in ("phase", "pct", "msg", "lang", "files", "zh_lines"):
                _job[k] = v
        _job["updated"] = time.time()


def _run_job(video, opts):
    try:
        res = video2srt.process_video(
            video,
            outdir=opts.get("outdir") or None,
            model=opts.get("model") or "large-v3",
            device=opts.get("device") or "auto",
            lang=opts.get("lang") or None,
            translate=bool(opts.get("translate", True)),
            trans_provider=opts.get("translator") or None,
            progress=_progress_single,
            cancel=_cancel,
        )
        _set_job(state="done", phase="done", pct=100, msg="全部完成", files=res["files"],
                 lang=res["lang"], updated=time.time())
    except video2srt.Cancelled:
        _set_job(state="cancelled", msg="已取消", updated=time.time())
    except Exception as e:
        _set_job(state="error", msg=str(e), updated=time.time())


def _run_batch(folder, videos, opts):
    model_name = opts.get("model") or "large-v3"
    device = opts.get("device") or "auto"
    lang = opts.get("lang") or None
    translate = bool(opts.get("translate", True))
    skip_existing = bool(opts.get("skip_existing", True))
    translator = opts.get("translator") or None
    outdir = Path(opts["outdir"]).expanduser().resolve() if opts.get("outdir") else None
    total = len(videos)

    def set_item(idx, **kw):
        with _lock:
            _job["queue"][idx].update(kw)
            _job["updated"] = time.time()

    def on_model_progress(ev):
        _set_job(phase="model", pct=ev.get("pct", 0), msg=ev.get("msg", ""), updated=time.time())

    # 先判断哪些可直接跳过，如果全跳过就不必加载大模型
    todo_indices = []
    for idx, v in enumerate(videos):
        if skip_existing and video2srt.has_existing_srt(v, outdir):
            set_item(idx, status="skipped", msg="已有字幕，已跳过")
        else:
            todo_indices.append(idx)

    if not todo_indices:
        _set_job(state="done", phase="done", pct=100,
                 done_count=total, ok_count=0, skipped_count=total, failed_count=0,
                 msg=f"全部跳过（共 {total} 个视频均已有字幕）", updated=time.time())
        return

    try:
        whisper = video2srt.load_whisper_model(
            model=model_name, device=device, progress=on_model_progress, cancel=_cancel,
        )
    except video2srt.Cancelled:
        _set_job(state="cancelled", msg="已取消", updated=time.time())
        return
    except Exception as e:
        _set_job(state="error", msg=f"加载模型失败: {e}", updated=time.time())
        return

    ok = 0
    failed = 0
    skipped = total - len(todo_indices)
    done_count = skipped
    all_files = []

    for idx in todo_indices:
        if _cancel.is_set():
            _set_job(state="cancelled",
                     msg=f"已取消（已完成 {ok}，跳过 {skipped}，失败 {failed}，剩余 {total - done_count}）",
                     done_count=done_count, ok_count=ok, skipped_count=skipped, failed_count=failed,
                     updated=time.time())
            return

        v = videos[idx]
        set_item(idx, status="running", msg="处理中...")
        with _lock:
            _job.update({
                "current_index": idx + 1,
                "current_video": str(v),
                "current_name": v.name,
                "phase": "extract",
                "pct": 0,
                "msg": f"[{idx + 1}/{total}] {v.name}: 抽取音轨...",
                "lang": None,
                "lines": [],
                "done_count": done_count,
                "ok_count": ok,
                "skipped_count": skipped,
                "failed_count": failed,
                "updated": time.time(),
            })

        def on_item_progress(ev, _idx=idx, _name=v.name):
            with _lock:
                if "lines" in ev:
                    _job["lines"] = ev["lines"]
                if "phase" in ev:
                    _job["phase"] = ev["phase"]
                if "pct" in ev:
                    _job["pct"] = ev["pct"]
                if "lang" in ev:
                    _job["lang"] = ev["lang"]
                if ev.get("msg"):
                    _job["msg"] = f"[{_idx + 1}/{total}] {_name}: {ev['msg']}"
                    _job["queue"][_idx]["msg"] = ev["msg"]
                _job["updated"] = time.time()

        try:
            res = video2srt.process_video(
                v,
                outdir=outdir,
                model=model_name,
                device=device,
                lang=lang,
                translate=translate,
                progress=on_item_progress,
                cancel=_cancel,
                whisper_model=whisper,
                trans_provider=translator,
            )
            ok += 1
            done_count += 1
            all_files.extend(res["files"])
            set_item(idx, status="done", lang=res["lang"], files=res["files"],
                     msg=f"完成 ({res['lang']})，生成 {len(res['files'])} 个字幕")
            _set_job(files=list(all_files), done_count=done_count, ok_count=ok,
                     skipped_count=skipped, failed_count=failed, updated=time.time())
        except video2srt.Cancelled:
            set_item(idx, status="cancelled", msg="已取消")
            _set_job(state="cancelled",
                     msg=f"已取消（已完成 {ok}，跳过 {skipped}，失败 {failed}）",
                     done_count=done_count, ok_count=ok, skipped_count=skipped, failed_count=failed,
                     files=list(all_files), updated=time.time())
            return
        except video2srt.TranslationFatalError as e:
            failed += 1
            done_count += 1
            set_item(idx, status="error", msg=str(e))
            _set_job(state="error", msg=f"批量已中止：{e}",
                     done_count=done_count, ok_count=ok, skipped_count=skipped,
                     failed_count=failed, files=list(all_files), updated=time.time())
            return
        except Exception as e:
            failed += 1
            done_count += 1
            set_item(idx, status="error", msg=str(e))
            _set_job(done_count=done_count, ok_count=ok, skipped_count=skipped,
                     failed_count=failed, updated=time.time())

    summary = f"批量完成：成功 {ok}，跳过 {skipped}，失败 {failed}（共 {total} 个视频）"
    _set_job(state="done", phase="done", pct=100, msg=summary,
             done_count=done_count, ok_count=ok, skipped_count=skipped, failed_count=failed,
             files=list(all_files), updated=time.time())


@app.get("/")
def index():
    return PAGE


def _drives():
    """Windows 下可访问的盘符列表，其他系统返回 ['/']。"""
    if os.name != "nt":
        return ["/"]
    out = []
    for c in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = Path(f"{c}:/")
        try:
            if root.exists():
                out.append(str(root))
        except OSError:
            continue
    return out


@app.get("/api/list")
def api_list():
    """列出某个目录下的视频文件和子目录，供前端挑文件或选定文件夹。"""
    raw = request.args.get("dir", "").strip()
    if not raw:
        raw = _JOB_STATE.get("last_dir") or (str(Path("G:/视频")) if Path("G:/视频").exists() else str(Path.home()))
    p = Path(raw).expanduser()
    if not p.exists() or not p.is_dir():
        p = Path.home()
    dirs, files = [], []
    err = None
    try:
        for entry in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            try:
                if entry.is_dir() and not entry.name.startswith((".", "$")):
                    dirs.append(entry.name)
                elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                    st = entry.stat()
                    files.append({"name": entry.name, "size": st.st_size,
                                  "mtime": int(st.st_mtime), "path": str(entry)})
            except OSError:
                continue
    except PermissionError:
        err = f"无权限读取: {p}"
    _JOB_STATE["last_dir"] = str(p)
    parent = str(p.parent) if p.parent != p else None
    return jsonify({"dir": str(p), "parent": parent, "dirs": dirs, "files": files,
                    "drives": _drives(), "error": err})


@app.get("/api/scan")
def api_scan():
    """预扫描指定文件夹下的所有视频，给前端在启动批量任务前确认数量与列表。"""
    raw = request.args.get("dir", "").strip()
    recursive = request.args.get("recursive", "1") not in ("0", "false", "False")
    if not raw:
        return jsonify({"error": "没有指定文件夹"}), 400
    p = Path(raw).expanduser()
    if not p.is_dir():
        return jsonify({"error": f"不是有效文件夹: {raw}"}), 400
    videos = video2srt.find_videos(p, recursive=recursive)
    items = []
    for v in videos:
        try:
            rel = str(v.relative_to(p.resolve()))
        except ValueError:
            rel = v.name
        try:
            sz = v.stat().st_size
        except OSError:
            sz = 0
        items.append({
            "name": v.name,
            "rel": rel,
            "path": str(v),
            "size": sz,
            "has_srt": video2srt.has_existing_srt(v),
        })
    return jsonify({"dir": str(p.resolve()), "count": len(items), "videos": items})


@app.post("/api/start")
def api_start():
    global _thread
    data = request.get_json(force=True, silent=True) or {}
    target = (data.get("path") or "").strip()
    if not target:
        return jsonify({"error": "没有选择视频或文件夹"}), 400
    p = Path(target).expanduser()
    if not p.exists():
        return jsonify({"error": f"路径不存在: {target}"}), 400

    if p.is_dir():
        recursive = bool(data.get("recursive", True))
        videos = video2srt.find_videos(p, recursive=recursive)
        if not videos:
            return jsonify({"error": f"文件夹里没有找到视频文件: {p}"}), 400
        root = p.resolve()
        queue = []
        for v in videos:
            try:
                rel = str(v.relative_to(root))
            except ValueError:
                rel = v.name
            queue.append({
                "path": str(v),
                "name": v.name,
                "rel": rel,
                "status": "pending",
                "msg": "等待中",
                "lang": None,
                "files": [],
            })
        with _lock:
            if _job.get("state") == "running":
                return jsonify({"error": "已有任务在运行，请先等待或取消"}), 409
            _job.clear()
            _job.update({
                "state": "running",
                "mode": "folder",
                "folder": str(root),
                "total": len(videos),
                "current_index": 0,
                "current_video": None,
                "current_name": None,
                "done_count": 0,
                "ok_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "phase": "model",
                "pct": 0,
                "msg": f"准备批量处理 {len(videos)} 个视频...",
                "lang": None,
                "lines": [],
                "files": [],
                "queue": queue,
                "updated": time.time(),
            })
        _cancel.clear()
        _thread = threading.Thread(target=_run_batch, args=(root, videos, data), daemon=True)
        _thread.start()
        return jsonify({"ok": True, "mode": "folder", "total": len(videos)})

    if not p.is_file():
        return jsonify({"error": f"文件不存在: {target}"}), 400
    with _lock:
        if _job.get("state") == "running":
            return jsonify({"error": "已有任务在运行，请先等待或取消"}), 409
        _job.clear()
        _job.update({
            "state": "running",
            "mode": "file",
            "phase": "extract",
            "pct": 0,
            "msg": "准备中...",
            "video": str(p.resolve()),
            "lang": None,
            "lines": [],
            "files": [],
            "queue": None,
            "updated": time.time(),
        })
    _cancel.clear()
    _thread = threading.Thread(target=_run_job, args=(str(p.resolve()), data), daemon=True)
    _thread.start()
    return jsonify({"ok": True, "mode": "file"})


@app.post("/api/cancel")
def api_cancel():
    if _get_job().get("state") == "running":
        _cancel.set()
        _set_job(msg="正在取消...")
    return jsonify({"ok": True})


@app.get("/api/status")
def api_status():
    return jsonify(_get_job())


@app.get("/api/translators")
def api_translators():
    """检查两个翻译引擎当前是否可用，供界面提示。"""
    probe = video2srt.probe_local_service()
    return jsonify({
        "deepseek": {"available": bool(video2srt._load_api_key())},
        "local": {
            "available": bool(probe.get("ok")),
            "model": probe.get("model", ""),
            "url": probe.get("url", ""),
            "models": probe.get("models", []),
            "error": probe.get("error", ""),
        },
    })


@app.get("/api/local-model")
def api_local_model_get():
    """读当前保存的本地模型地址和模型名，并顺便探一下通不通。"""
    cfg = video2srt.load_settings()
    url = video2srt.normalize_api_base(
        os.getenv("LOCAL_TRANS_URL") or cfg.get("local_url") or video2srt.DEFAULT_LOCAL_URL
    )
    probe = video2srt.probe_local_service(url, cfg.get("local_model") or None)
    return jsonify({
        "url": url,
        "model": cfg.get("local_model") or probe.get("model", ""),
        "saved_model": cfg.get("local_model") or "",
        "ok": bool(probe.get("ok")),
        "models": probe.get("models", []),
        "error": probe.get("error", ""),
        "from_env": bool(os.getenv("LOCAL_TRANS_URL")),
    })


@app.post("/api/local-model")
def api_local_model_post():
    """保存本地模型地址/模型名，并立刻测试连通性。"""
    data = request.get_json(silent=True) or {}
    url = video2srt.normalize_api_base(data.get("url") or "")
    model = (data.get("model") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "请填写地址，例如 http://127.0.0.1:1234/v1"}), 400
    probe = video2srt.probe_local_service(url, model or None)
    if not probe.get("ok"):
        # 连不上也先把地址存下来，方便稍后服务起来直接用
        video2srt.save_settings(local_url=url, local_model=model)
        return jsonify({
            "ok": False, "saved": True, "url": url, "model": model,
            "models": [], "error": probe.get("error", "连接失败"),
        })
    saved_model = model or probe.get("model", "")
    video2srt.save_settings(local_url=url, local_model=saved_model)
    return jsonify({
        "ok": True, "saved": True, "url": url, "model": saved_model,
        "models": probe.get("models", []), "error": "",
    })


@app.get("/api/download")
def api_download():
    path = request.args.get("path", "")
    job = _get_job()
    allowed = set(job.get("files") or [])
    for it in (job.get("queue") or []):
        allowed.update(it.get("files") or [])
    if path not in allowed or not Path(path).is_file():
        return jsonify({"error": "文件不可下载"}), 404
    return send_file(path, as_attachment=True)


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>视频字幕生成器</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#2a2f3a;--fg:#e6e8ee;--mut:#8a90a0;--acc:#4c8dff;--ok:#3fb950;--warn:#d29922;--err:#f85149}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:940px;margin:0 auto;padding:24px}
h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--mut);margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:14px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.row+.row{margin-top:10px}
input[type=text],select{background:#11141a;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:7px 10px;font-size:13px}
input[type=text]{flex:1;min-width:200px}
button{background:#232833;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:8px 14px;font-size:13px;cursor:pointer}
button:hover{border-color:#3d4657}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.secondary{background:#1d2a3d;border-color:#2f4c75;color:#cfe0ff}
button:disabled{opacity:.45;cursor:not-allowed}
#picker{max-height:260px;overflow:auto;margin-top:10px;border:1px solid var(--line);border-radius:6px;display:none}
.it{padding:6px 10px;cursor:pointer;border-bottom:1px solid #20242d;display:flex;justify-content:space-between;gap:10px}
.it:hover{background:#202531}
.it.sel{background:#1b2b47}
.it .sz{color:var(--mut);white-space:nowrap}
.path{color:var(--mut);font-size:12px;word-break:break-all}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:10px;margin-right:6px;background:#232833;color:var(--mut)}
.tag.dir{background:#1d2a3d;color:#8cb8ff}
.tag.file{background:#1f2e24;color:#7ee787}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.chip{font-size:12px;color:var(--mut);border:1px solid var(--line);border-radius:20px;padding:2px 10px}
.chip.on{color:#fff;border-color:var(--acc);background:#1e2c46}
.bar{height:10px;background:#11141a;border-radius:6px;overflow:hidden;margin-top:8px}
.bar>i{display:block;height:100%;width:0;background:var(--acc);transition:width .3s}
.bar.total>i{background:var(--ok)}
#msg{margin-top:10px;font-size:13px}
#msg.err{color:var(--err)}
#msg.ok{color:var(--ok)}
#lines{max-height:260px;overflow:auto;margin-top:10px;font-size:13px}
#lines div{padding:2px 0;border-bottom:1px solid #20242d}
#lines .t{color:var(--mut);margin-right:8px;font-family:Consolas,monospace;font-size:12px}
#queue{max-height:260px;overflow:auto;margin-top:10px;font-size:13px}
.qit{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 4px;border-bottom:1px solid #20242d}
.qit .qname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.qit .qmsg{color:var(--mut);font-size:12px;white-space:nowrap}
.badge{font-size:11px;padding:1px 7px;border-radius:10px;white-space:nowrap}
.b-pending{background:#232833;color:var(--mut)}
.b-running{background:#1e2c46;color:#7cb3ff}
.b-done{background:#17321f;color:var(--ok)}
.b-skipped{background:#332b18;color:var(--warn)}
.b-error{background:#3a1d1d;color:var(--err)}
.b-cancelled{background:#2c2529;color:var(--mut)}
#files .f{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #20242d;gap:10px}
a.dl{color:var(--acc);text-decoration:none;white-space:nowrap}
.hint{color:var(--mut);font-size:12px}
label.opt{display:flex;gap:6px;align-items:center;color:var(--mut)}
</style>
</head>
<body>
<div class="wrap">
  <h1>视频字幕生成器</h1>
  <div class="sub">本地识别音轨生成 SRT，非中文自动再出一份中文字幕；支持单个视频或整个文件夹批量处理。</div>

  <div class="card">
    <div class="row">
      <select id="drive" style="max-width:90px"></select>
      <input type="text" id="dirInput" placeholder="输入或粘贴文件夹路径，比如 G:\视频\电影">
      <button id="btnGo">跳转</button>
      <button class="secondary" id="btnPickFolder">选定当前文件夹（批量）</button>
    </div>
    <div class="row">
      <span id="chosenTag"></span>
      <span class="path" id="chosen">点击下方视频选择单个文件，或点右上角“选定当前文件夹（批量）”</span>
    </div>
    <div id="folderOpts" class="row" style="display:none">
      <label class="opt"><input type="checkbox" id="recursive" checked> 包含子文件夹</label>
      <label class="opt"><input type="checkbox" id="skipExisting" checked> 跳过已有同名 .srt</label>
      <span class="hint" id="scanInfo"></span>
    </div>
    <div id="picker"></div>
  </div>

  <div class="card">
    <div class="row">
      <label class="opt">模型
        <select id="model">
          <option value="tiny">tiny（最快，试试用）</option>
          <option value="small">small</option>
          <option value="medium">medium</option>
          <option value="large-v3" selected>large-v3（最准）</option>
        </select>
      </label>
      <label class="opt">语言
        <select id="lang">
          <option value="">自动检测</option>
          <option value="zh">中文</option>
          <option value="en">英语</option>
          <option value="ja">日语</option>
          <option value="ko">韩语</option>
        </select>
      </label>
      <label class="opt"><input type="checkbox" id="translate" checked> 非中文时翻译成中文</label>
      <label class="opt">翻译引擎
        <select id="translator">
          <option value="deepseek" selected>DeepSeek（云端）</option>
          <option value="local">本地模型</option>
        </select>
      </label>
    </div>
    <div class="row">
      <span class="hint" id="transHint"></span>
    </div>
    <div class="row" id="localRow" style="display:none">
      <label class="opt">本地模型地址
        <input type="text" id="localUrl" placeholder="http://127.0.0.1:1234/v1" style="max-width:280px">
      </label>
      <label class="opt">模型
        <input type="text" id="localModel" list="localModelList" placeholder="留空自动选择" style="max-width:220px">
        <datalist id="localModelList"></datalist>
      </label>
      <button type="button" id="btnSaveLocal">测试并保存</button>
      <span class="hint" id="localHint"></span>
    </div>
    <div class="row">
      <button class="primary" id="btnStart" disabled>开始生成</button>
      <button id="btnCancel" disabled>取消</button>
      <span class="hint" id="statusText"></span>
    </div>

    <div id="totalWrap" style="display:none;margin-top:10px">
      <div class="row" style="justify-content:space-between">
        <span class="hint" id="totalLabel">总进度</span>
        <span class="hint" id="totalPct">0%</span>
      </div>
      <div class="bar total"><i id="totalBar"></i></div>
    </div>

    <div class="bar"><i id="bar"></i></div>
    <div class="chips" id="chips"></div>
    <div id="msg"></div>
  </div>

  <div class="card" id="queueCard" style="display:none">
    <div class="row" style="justify-content:space-between">
      <b>批量队列</b>
      <span class="hint" id="queueSummary"></span>
    </div>
    <div id="queue"></div>
  </div>

  <div class="card" id="linesCard" style="display:none">
    <div class="row"><b>当前识别内容</b><span class="hint" id="linesCount"></span></div>
    <div id="lines"></div>
  </div>

  <div class="card" id="filesCard" style="display:none">
    <b>生成的字幕</b>
    <div id="files"></div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
let selected = null;       // 选中的文件或文件夹路径
let selectedMode = null;   // "file" | "folder"
let curDir = "";
let pollTimer = null;
let lastLines = 0;
let lastVideo = null;

const PHASES = {extract:"抽取音轨", model:"加载模型", transcribe:"识别语音", translate:"翻译成中文", done:"完成"};
const STATUS_TXT = {pending:"等待", running:"处理中", done:"完成", skipped:"已跳过", error:"失败", cancelled:"已取消"};

const fmtSize = n => n > 1e9 ? (n/1e9).toFixed(2)+" GB" : n > 1e6 ? (n/1e6).toFixed(1)+" MB" : (n/1e3).toFixed(0)+" KB";
const fmtTs = s => { const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=Math.floor(s%60);
  return (h?String(h).padStart(2,"0")+":":"")+String(m).padStart(2,"0")+":"+String(x).padStart(2,"0"); };
const escapeHtml = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

async function loadDir(dir){
  const url = "/api/list" + (dir ? "?dir=" + encodeURIComponent(dir) : "");
  const r = await fetch(url); const d = await r.json();
  if (!r.ok) { alert(d.error || "读取目录失败"); return; }
  curDir = d.dir;
  $("dirInput").value = d.dir;
  const sel = $("drive"); const curDrive = d.dir.slice(0, 3).toUpperCase();
  if (!sel.options.length || sel.dataset.sig !== (d.drives || []).join(",")) {
    sel.innerHTML = (d.drives || []).map(dr => '<option value="' + dr + '">' + dr + '</option>').join("");
    sel.dataset.sig = (d.drives || []).join(",");
  }
  if (d.drives && d.drives.length && d.drives.indexOf(curDrive) >= 0) sel.value = curDrive;

  const box = $("picker"); box.innerHTML = ""; box.style.display = "block";
  const sep = d.dir.indexOf("/") >= 0 && d.dir.indexOf("\\") < 0 ? "/" : "\\";
  if (d.parent) {
    const it = document.createElement("div"); it.className = "it";
    it.innerHTML = '<span>⬆ 上一级</span>';
    it.onclick = () => loadDir(d.parent);
    box.appendChild(it);
  }
  d.dirs.forEach(name => {
    const it = document.createElement("div"); it.className = "it";
    it.innerHTML = '<span>📁 ' + escapeHtml(name) + '</span>';
    it.onclick = () => loadDir(curDir.replace(/[\\/]+$/, "") + sep + name);
    box.appendChild(it);
  });
  d.files.forEach(f => {
    const it = document.createElement("div"); it.className = "it";
    it.innerHTML = '<span>🎬 ' + escapeHtml(f.name) + '</span><span class="sz">' + fmtSize(f.size) + '</span>';
    it.onclick = () => {
      selected = f.path;
      selectedMode = "file";
      $("chosenTag").innerHTML = '<span class="tag file">单文件</span>';
      $("chosen").textContent = f.path;
      $("folderOpts").style.display = "none";
      $("btnStart").disabled = false;
      $("btnStart").textContent = "开始生成";
      document.querySelectorAll("#picker .it").forEach(x => x.classList.remove("sel"));
      it.classList.add("sel");
    };
    box.appendChild(it);
  });
  if (d.error) { const it = document.createElement("div"); it.className = "it"; it.textContent = d.error; box.appendChild(it); }
  if (!d.dirs.length && !d.files.length && !d.parent) box.insertAdjacentHTML("beforeend", '<div class="it">这个目录里没有视频文件</div>');
  if (!d.dirs.length && !d.files.length && d.parent) box.insertAdjacentHTML("beforeend", '<div class="it" style="color:var(--mut)">这个目录里没有视频文件，可点上方“上一级”返回</div>');
}

async function scanSelectedFolder(){
  if (selectedMode !== "folder" || !selected) return;
  $("scanInfo").textContent = "正在扫描视频...";
  const rec = $("recursive").checked ? "1" : "0";
  const r = await fetch("/api/scan?dir=" + encodeURIComponent(selected) + "&recursive=" + rec);
  const d = await r.json();
  if (!r.ok) {
    $("scanInfo").textContent = d.error || "扫描失败";
    $("btnStart").disabled = true;
    return;
  }
  const hasSrt = (d.videos || []).filter(v => v.has_srt).length;
  $("scanInfo").textContent = d.count
    ? ("共找到 " + d.count + " 个视频" + (hasSrt ? "（其中 " + hasSrt + " 个已有 .srt）" : ""))
    : "该文件夹内没有视频文件";
  $("btnStart").disabled = d.count === 0;
  $("btnStart").textContent = d.count ? ("开始批量生成（" + d.count + " 个视频）") : "开始生成";
}

$("btnPickFolder").onclick = () => {
  const dir = curDir || $("dirInput").value.trim();
  if (!dir) return;
  selected = dir;
  selectedMode = "folder";
  $("chosenTag").innerHTML = '<span class="tag dir">批量文件夹</span>';
  $("chosen").textContent = dir;
  $("folderOpts").style.display = "flex";
  document.querySelectorAll("#picker .it").forEach(x => x.classList.remove("sel"));
  scanSelectedFolder();
};

$("recursive").onchange = () => scanSelectedFolder();
$("btnGo").onclick = () => loadDir($("dirInput").value.trim() || "");
$("dirInput").onkeydown = e => { if (e.key === "Enter") $("btnGo").click(); };
$("drive").onchange = () => loadDir($("drive").value);
loadDir("");

let TRANS_INFO = {deepseek:{available:true}, local:{available:false, model:""}};
function fillModelOptions(models){
  $("localModelList").innerHTML = (models || []).map(m => '<option value="' + m + '"></option>').join("");
}
async function refreshTransHint(){
  try {
    const r = await fetch("/api/translators");
    TRANS_INFO = await r.json();
  } catch(e) {}
  const v = $("translator").value;
  $("localRow").style.display = v === "local" ? "flex" : "none";
  const el = $("transHint");
  if (v !== "local") {
    el.textContent = TRANS_INFO.deepseek.available ? "" : "未检测到 DeepSeek API Key，请先运行 set_key.cmd，或改用本地模型";
  } else {
    el.textContent = TRANS_INFO.local.available
      ? "本地模型已就绪：" + TRANS_INFO.local.model + " @ " + TRANS_INFO.local.url
      : "本地模型服务连不上（检查下面的地址，或确认服务已启动）";
  }
}
async function loadLocalConfig(){
  try {
    const r = await fetch("/api/local-model");
    const d = await r.json();
    $("localUrl").value = d.url || "";
    $("localModel").value = d.saved_model || "";
    fillModelOptions(d.models);
    $("localHint").textContent = d.ok ? ("已连通，可用模型 " + (d.models || []).length + " 个") : ("未连通：" + (d.error || ""));
  } catch(e) {}
}
$("btnSaveLocal").onclick = async () => {
  $("localHint").textContent = "测试中...";
  try {
    const r = await fetch("/api/local-model", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({url: $("localUrl").value.trim(), model: $("localModel").value.trim()})});
    const d = await r.json();
    if (d.url) $("localUrl").value = d.url;
    if (d.model) $("localModel").value = d.model;
    fillModelOptions(d.models);
    $("localHint").textContent = d.ok ? ("已保存并连通：" + d.model) : ("已保存，但连不上：" + (d.error || ""));
  } catch(e) {
    $("localHint").textContent = "保存失败：" + e;
  }
  refreshTransHint();
};
$("translator").onchange = refreshTransHint;
loadLocalConfig();
refreshTransHint();

$("btnStart").onclick = async () => {
  if (!selected) return;
  const body = {
    path: selected,
    model: $("model").value,
    lang: $("lang").value || null,
    translate: $("translate").checked,
    translator: $("translator").value,
    recursive: $("recursive").checked,
    skip_existing: $("skipExisting").checked,
  };
  const r = await fetch("/api/start", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  const d = await r.json();
  if (!r.ok) { showMsg(d.error || "启动失败", "err"); return; }
  $("btnStart").disabled = true; $("btnCancel").disabled = false;
  $("linesCard").style.display = "none"; $("filesCard").style.display = "none";
  $("lines").innerHTML = ""; $("files").innerHTML = ""; $("chips").innerHTML = "";
  lastLines = 0; lastVideo = null;
  if (!pollTimer) pollTimer = setInterval(poll, 800);
  poll();
};

$("btnCancel").onclick = async () => { await fetch("/api/cancel", {method:"POST"}); };

function showMsg(t, cls){ const m=$("msg"); m.textContent=t||""; m.className=cls||""; }

function poll(){
  fetch("/api/status").then(r=>r.json()).then(s=>{
    if (s.state === "idle") return;
    const isFolder = s.mode === "folder";
    const ph = s.phase || "extract";
    $("bar").style.width = (s.pct || 0) + "%";

    if (isFolder) {
      $("totalWrap").style.display = "block";
      const total = s.total || 1;
      const done = s.done_count || 0;
      // 把当前文件内部进度也平滑算进总进度
      const partial = s.state === "running" && s.current_index ? ((s.pct || 0) / 100) * 0.99 : 0;
      const tpct = s.state === "done" ? 100 : Math.min(99, Math.round((done + partial) / total * 100));
      $("totalBar").style.width = tpct + "%";
      $("totalPct").textContent = done + " / " + total + " (" + tpct + "%)";
      $("totalLabel").textContent = s.current_name && s.state === "running"
        ? ("正在处理第 " + s.current_index + "/" + total + " 个：" + s.current_name)
        : "批量总进度";
      $("statusText").textContent = (PHASES[ph] || ph) + (s.pct != null ? "  " + Math.round(s.pct) + "%" : "");
      renderQueue(s.queue || [], s);
    } else {
      $("totalWrap").style.display = "none";
      $("queueCard").style.display = "none";
      $("statusText").textContent = (PHASES[ph] || ph) + (s.pct != null ? "  " + Math.round(s.pct) + "%" : "");
    }

    renderChips(s, ph);
    if (s.msg) showMsg(s.msg, s.state === "error" ? "err" : s.state === "done" ? "ok" : "");

    // 批量切换视频时清空字幕实时区
    const curVid = isFolder ? s.current_video : s.video;
    if (curVid !== lastVideo) {
      lastVideo = curVid;
      lastLines = 0;
      $("lines").innerHTML = "";
    }
    if (s.lines && s.lines.length) renderLines(s.lines, s.lang);
    if (s.files && s.files.length) renderFiles(s.files);

    if (s.state === "done") {
      $("bar").style.width = "100%";
      renderFiles(s.files || []);
      stopPolling(); $("btnStart").disabled = false; $("btnCancel").disabled = true;
      if (!isFolder) {
        $("statusText").textContent = s.lang && s.lang.startsWith("zh") ? "完成（中文视频，无需翻译）" : "完成";
      } else {
        $("statusText").textContent = "批量完成";
      }
    } else if (s.state === "error" || s.state === "cancelled") {
      stopPolling(); $("btnStart").disabled = false; $("btnCancel").disabled = true;
      if (s.state === "error" && s.msg) showMsg("出错：" + s.msg, "err");
    }
  });
}

function stopPolling(){ if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

function renderChips(s, ph){
  const order = ["extract","model","transcribe","translate","done"];
  const idx = order.indexOf(ph);
  $("chips").innerHTML = order.slice(0,3).concat(s.lang && !String(s.lang).startsWith("zh") ? ["translate"] : []).map(p=>{
    const on = order.indexOf(p) <= idx ? " on" : "";
    return '<span class="chip'+on+'">' + PHASES[p] + '</span>';
  }).join("");
}

function renderQueue(queue, s){
  $("queueCard").style.display = queue.length ? "block" : "none";
  $("queueSummary").textContent = "成功 " + (s.ok_count||0) + " · 跳过 " + (s.skipped_count||0) + " · 失败 " + (s.failed_count||0) + " / 共 " + (s.total||queue.length);
  $("queue").innerHTML = queue.map((it, i) => {
    const st = it.status || "pending";
    return '<div class="qit">'
      + '<span class="badge b-' + st + '">' + (STATUS_TXT[st] || st) + '</span>'
      + '<span class="qname" title="' + escapeHtml(it.path) + '">' + (i+1) + '. ' + escapeHtml(it.rel || it.name) + '</span>'
      + '<span class="qmsg">' + escapeHtml(it.msg || "") + '</span>'
      + '</div>';
  }).join("");
}

function renderLines(lines, lang){
  const box = $("lines"); $("linesCard").style.display = "block";
  $("linesCount").textContent = " " + lines.length + " 条" + (lang ? " · 语言: " + lang : "");
  for (let i = lastLines; i < lines.length; i++) {
    const d = document.createElement("div");
    d.innerHTML = '<span class="t">' + fmtTs(lines[i].start) + '</span>' + escapeHtml(lines[i].text);
    box.appendChild(d);
  }
  if (lines.length > lastLines) box.scrollTop = box.scrollHeight;
  lastLines = lines.length;
}

function renderFiles(files){
  $("filesCard").style.display = files.length ? "block" : "none";
  $("files").innerHTML = files.map(f => {
    const name = f.split(/[\\/]/).pop();
    return '<div class="f"><span title="' + escapeHtml(f) + '">' + escapeHtml(name) + '</span>'
      + '<a class="dl" href="/api/download?path=' + encodeURIComponent(f) + '">下载</a></div>';
  }).join("");
}

// 页面刷新时如果后台正在跑任务，自动恢复轮询
fetch("/api/status").then(r=>r.json()).then(s=>{
  if (s.state === "running") {
    $("btnStart").disabled = true; $("btnCancel").disabled = false;
    pollTimer = setInterval(poll, 800);
    poll();
  }
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}"
    print(f"视频字幕生成器已启动: {url}  (Ctrl+C 退出)")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
