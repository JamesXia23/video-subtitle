#!/usr/bin/env python3
"""download_model.py — 从 ModelScope（国内快）下载 faster-whisper 模型到本地 models/<名字>。

用法:
    python download_model.py large-v3            # 下载到 ./models/large-v3
    python download_model.py large-v3 --out D:/models
"""
import argparse
import concurrent.futures as cf
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

API = "https://www.modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master"
FILE_API = "https://www.modelscope.cn/api/v1/models/{repo}/repo?Revision=master&FilePath={name}"

REPO_PREFIX = "Systran/faster-whisper-"


def list_files(repo: str):
    with urllib.request.urlopen(API.format(repo=repo), timeout=30) as r:
        data = json.loads(r.read())
    files = data.get("Files") or data.get("Data", {}).get("Files") or []
    return [(f["Name"], int(f.get("Size") or 0)) for f in files if f.get("Name") and not f["Name"].startswith(".")]


def download_chunk(url: str, start: int, end: int, path: Path, part: Path, retries: int = 3):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                buf = r.read()
            if len(buf) != end - start + 1:
                raise IOError(f"chunk short: {len(buf)} != {end - start + 1}")
            with open(part, "wb") as f:
                f.write(buf)
            return True
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(1 + attempt)
    return False


def download_file(name: str, size: int, dest: Path, chunks: int = 8):
    url = FILE_API.format(repo=REPO_PREFIX + MODEL, name=name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size == size:
        print(f"  跳过（已存在）: {name}", flush=True)
        return
    if size < 4 * 1024 * 1024 or size < 0:
        with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as f:
            f.write(r.read())
        print(f"  完成: {name} ({size} B)", flush=True)
        return
    # 大文件切成多块并发下载，再按顺序拼回去
    n = max(chunks, 1)
    step = (size + n - 1) // n
    parts = [dest.with_suffix(dest.suffix + f".part{i}") for i in range(n)]
    t0 = time.time()
    done = 0

    def run(i):
        s = i * step
        e = min(size - 1, s + step - 1)
        if s > e:
            return
        download_chunk(url, s, e, dest, parts[i])

    with cf.ThreadPoolExecutor(max_workers=n) as ex:
        futs = {ex.submit(run, i): i for i in range(n)}
        for fut in cf.as_completed(futs):
            fut.result()
            done += 1
            print(f"  {name}: 块 {done}/{n} 完成 ({time.time()-t0:.0f}s)", flush=True)

    tmp = dest.with_suffix(dest.suffix + ".assembling")
    with open(tmp, "wb") as out:
        for i, p in enumerate(parts):
            with open(p, "rb") as f:
                while True:
                    b = f.read(4 * 1024 * 1024)
                    if not b:
                        break
                    out.write(b)
            p.unlink(missing_ok=True)
    got = tmp.stat().st_size
    if got != size:
        tmp.unlink(missing_ok=True)
        raise IOError(f"{name} 大小不对: 期望 {size}, 得到 {got}")
    os.replace(tmp, dest)
    print(f"  完成: {name} ({size/1048576:.0f} MB, 用时 {time.time()-t0:.0f}s)", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("model", help="模型尺寸: tiny/base/small/medium/large-v3")
    ap.add_argument("--out", default=None, help="模型保存根目录（默认 ./models）")
    ap.add_argument("--chunks", type=int, default=8, help="大文件并发块数")
    args = ap.parse_args()
    MODEL = args.model
    repo = REPO_PREFIX + args.model
    root = Path(args.out).expanduser().resolve() if args.out else Path(__file__).resolve().parent / "models"
    dest_dir = root / args.model
    print(f"从 ModelScope 下载 {repo} -> {dest_dir}", flush=True)
    files = list_files(repo)
    if not files:
        sys.exit("ModelScope 上没有找到文件列表")
    for name, size in files:
        download_file(name, size, dest_dir / name, chunks=args.chunks)
    print("模型已就绪:", dest_dir)
