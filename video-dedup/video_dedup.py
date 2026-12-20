#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨两个文件夹查找 L2 级重复视频（只读，不修改/删除任何文件）。

L2 级 = 内容相同但文件哈希不同：重新编码过，分辨率/码率/帧率/封装不同
（例如 720p.mp4 与 1080p.mkv 是同一段内容）。

用法：把本脚本放在只含两个视频文件夹的目录里，直接运行
    python video_dedup_l2.py
脚本会自动取当前目录下的两个子文件夹（递归包含子文件夹）做 A×B 跨文件夹比对，
结果写到当前目录的 dedup_out/。也可显式指定：python video_dedup_l2.py <文件夹A> <文件夹B>

流程：
  1. ffprobe 盘点两个文件夹内所有视频的时长/分辨率/编码/码率
  2. 只做 A×B 跨文件夹配对，按时长容差分桶缩小候选
  3. 每个候选视频均匀抽 N 帧 -> 32x32 灰度 -> pHash（63 位 DCT 感知哈希）
  4. 对候选对：逐帧比对 pHash 汉明距离 + 音频频带特征相关性
  5. 输出 report.csv、report.html（带并排抽帧对比图）、unmatched_*.txt

依赖：Python 3.10+、numpy、PATH 中的 ffmpeg / ffprobe。
"""

from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import html
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".rmvb", ".rm", ".3gp",
    ".ogv", ".f4v", ".vob", ".asf", ".divx", ".f4p",
}

VERDICT_ORDER = {
    "L2-AV": 0,
    "L2-V-no-audio": 1,
    "L2-V-audio-diff": 2,
    "L2-A-weak-video": 3,
    "L2-A-video-unreadable": 4,
}

# ---------------------------------------------------------------- ffprobe

def _tofloat(v):
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _parse_fps(v):
    try:
        n, d = str(v).split("/")
        d = float(d)
        return round(float(n) / d, 3) if d else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def probe_file(path, min_duration):
    """返回 (meta, None) 或 (None, 跳过原因)。"""
    cmd = [FFPROBE, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", path]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, "ffprobe timeout"
    except OSError as e:
        return None, f"ffprobe: {e}"
    if p.returncode != 0:
        lines = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, (lines[-1] if lines else "ffprobe failed")[:200]
    try:
        info = json.loads(p.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None, "bad ffprobe json"

    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    v = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            v = s
            break
    if v is None:
        return None, "no video stream"

    duration = _tofloat(fmt.get("duration")) or _tofloat(v.get("duration")) or 0.0
    if duration < min_duration:
        return None, f"too short ({duration:.1f}s)"

    width = int(v.get("width") or 0)
    height = int(v.get("height") or 0)
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(_tofloat(sd.get("rotation")) or 0)
    if rot == 0:
        rot = int(_tofloat((v.get("tags") or {}).get("rotate")) or 0)
    if abs(rot) % 180 == 90:
        width, height = height, width
    if width <= 0 or height <= 0:
        return None, "invalid dimensions"

    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    try:
        st = os.stat(path)
    except OSError:
        return None, "stat failed"

    meta = {
        "path": path,
        "name": os.path.basename(path),
        "size": st.st_size,
        "mtime": int(st.st_mtime),
        "duration": round(float(duration), 3),
        "width": width,
        "height": height,
        "vcodec": v.get("codec_name") or "?",
        "fps": _parse_fps(v.get("avg_frame_rate") or v.get("r_frame_rate")),
        "bitrate": int(_tofloat(fmt.get("bit_rate")) or 0),
        "has_audio": audio is not None,
        "acodec": (audio.get("codec_name") if audio else None) or "",
        "achannels": int(audio.get("channels") or 0) if audio else 0,
    }
    return meta, None


def collect_paths(root, exts):
    out = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in exts:
                out.append(os.path.join(dirpath, fn))
    out.sort()
    return out


def scan_folder(root, exts, workers, min_duration, label):
    paths = collect_paths(root, exts)
    metas, errors = [], []
    if not paths:
        return metas, errors
    print(f"[{label}] 发现 {len(paths)} 个视频文件，读取元数据 ...", flush=True)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(probe_file, p, min_duration): p for p in paths}
        for fut in as_completed(futs):
            path = futs[fut]
            done += 1
            try:
                meta, err = fut.result()
            except Exception as e:  # noqa: BLE001
                meta, err = None, repr(e)
            if meta is not None:
                metas.append(meta)
            else:
                errors.append((path, err))
            if done % 100 == 0 or done == len(paths):
                print(f"[{label}] 读取元数据 {done}/{len(paths)}", end="\r", flush=True)
    print()
    metas.sort(key=lambda m: (m["duration"], m["path"]))
    return metas, errors


# ------------------------------------------------------------ candidates

def find_candidates(files_a, files_b, tol_abs, tol_rel):
    sb = sorted(files_b, key=lambda m: m["duration"])
    durs = [m["duration"] for m in sb]
    pairs = []
    for a in files_a:
        tol = max(tol_abs, tol_rel * a["duration"])
        lo = bisect.bisect_left(durs, a["duration"] - tol)
        hi = bisect.bisect_right(durs, a["duration"] + tol)
        for j in range(lo, hi):
            pairs.append((a, sb[j]))
    return pairs


# ------------------------------------------------------- video fingerprint

def _dct_matrix(n=32):
    k = np.arange(n, dtype=np.float64)[:, None]
    i = np.arange(n, dtype=np.float64)[None, :]
    m = np.cos(np.pi * (2 * i + 1) * k / (2 * n))
    return m.astype(np.float32)


_DCT32 = _dct_matrix(32)


def phash_bits(gray32):
    """32x32 灰度帧 -> 63 位感知哈希（整数）。"""
    coef = _DCT32 @ gray32 @ _DCT32.T
    low = coef[:8, :8].ravel()[1:]  # 去掉 DC，取前 8x8 低频
    med = np.median(low)
    bits = np.packbits(low > med)
    return int.from_bytes(bits.tobytes(), "little")


def grab_gray(path, t, timeout=120):
    """在时刻 t 取一帧，归一化到 32x32 灰度，返回 float32 数组或 None。"""
    cmd = [
        FFMPEG, "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", path,
        "-an", "-sn", "-dn", "-frames:v", "1",
        "-vf", "scale=iw*sar:ih,setsar=1,scale=32:32:flags=area,format=gray",
        "-f", "rawvideo", "-",
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode != 0 or len(p.stdout) < 1024:
        return None
    return np.frombuffer(p.stdout[:1024], dtype=np.uint8).reshape(32, 32).astype(np.float32)


def frame_fingerprint(path, duration, samples):
    hashes = []
    for i in range(samples):
        t = duration * (i + 0.5) / samples
        g = grab_gray(path, t)
        hashes.append(None if g is None else phash_bits(g))
    return hashes


class FrameCache:
    """按 (路径, 大小, mtime, 时长, 抽帧数) 缓存抽帧指纹，支持断点续跑。"""

    def __init__(self, cache_dir, samples):
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.samples = samples

    def _file(self, meta):
        key = hashlib.sha1(meta["path"].encode("utf-8")).hexdigest()
        return self.dir / f"{key}_{self.samples}.json"

    def load(self, meta):
        f = self._file(meta)
        try:
            d = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if (d.get("size") == meta["size"] and d.get("mtime") == meta["mtime"]
                and d.get("duration") == meta["duration"]):
            return d.get("hashes")
        return None

    def save(self, meta, hashes):
        f = self._file(meta)
        tmp = f.with_name(f.name + ".tmp")
        payload = {
            "path": meta["path"], "size": meta["size"],
            "mtime": meta["mtime"], "duration": meta["duration"],
            "hashes": hashes,
        }
        tmp.write_text(json.dumps(payload), "utf-8")
        os.replace(tmp, f)


# ------------------------------------------------------- audio fingerprint

AUDIO_SR = 8000
AUDIO_NFFT = 400      # 50 ms 窗
AUDIO_HOP = 160       # 20 ms 步进
AUDIO_BANDS = 24


def _audio_bands(x):
    n = 1 + (len(x) - AUDIO_NFFT) // AUDIO_HOP
    if n < 25:
        return None
    win = np.hanning(AUDIO_NFFT).astype(np.float32)
    freqs = np.fft.rfftfreq(AUDIO_NFFT, 1.0 / AUDIO_SR)
    edges = np.geomspace(80.0, 3800.0, AUDIO_BANDS + 1)
    band_cols = []
    for i in range(AUDIO_BANDS):
        cols = np.where((freqs >= edges[i]) & (freqs < edges[i + 1]))[0]
        if cols.size == 0:
            cols = np.array([int(np.argmin(np.abs(freqs - edges[i])))])
        band_cols.append(cols)
    feat = np.empty((n, AUDIO_BANDS), dtype=np.float32)
    offs = np.arange(AUDIO_NFFT)
    chunk = 4096
    for s in range(0, n, chunk):
        e = min(s + chunk, n)
        idx = (np.arange(s, e)[:, None] * AUDIO_HOP) + offs[None, :]
        spec = np.abs(np.fft.rfft(x[idx] * win, axis=1)) ** 2
        for bi, cols in enumerate(band_cols):
            feat[s:e, bi] = spec[:, cols].mean(axis=1)
    feat = np.log10(feat + 1e-10)
    return feat.astype(np.float32)


def audio_feature(path, max_seconds):
    """解码音轨（单声道 8kHz，最多 max_seconds 秒）-> (帧数, 24) 的频带能量特征。"""
    cmd = [
        FFMPEG, "-v", "error", "-nostdin", "-i", path, "-vn",
        "-map", "0:a:0", "-ac", "1", "-ar", str(AUDIO_SR),
        "-t", str(max_seconds), "-f", "s16le", "-",
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=900)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode != 0 or len(p.stdout) < AUDIO_SR * 2 * 2:
        return None
    x = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    return _audio_bands(x)


def _corr(a, b):
    a = a - a.mean()
    b = b - b.mean()
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.sum(a * b) / denom) if denom > 0 else 0.0


def audio_similarity(fa, fb, max_lag=8):
    """两段音频特征的最大相关系数，允许 ±max_lag 帧（±0.16s）的微小偏移。"""
    n = min(len(fa), len(fb))
    if n < 25:
        return None
    a = fa[:n]
    b = fb[:n]
    best = _corr(a, b)
    for lag in range(1, max_lag + 1):
        best = max(best, _corr(a[lag:], b[: n - lag]), _corr(a[: n - lag], b[lag:]))
    return best


_audio_lru: "OrderedDict[str, object]" = OrderedDict()
_audio_lock = threading.Lock()


def get_audio_feature(path, max_seconds):
    with _audio_lock:
        if path in _audio_lru:
            _audio_lru.move_to_end(path)
            return _audio_lru[path]
    feat = audio_feature(path, max_seconds)
    with _audio_lock:
        _audio_lru[path] = feat
        while len(_audio_lru) > 16:
            _audio_lru.popitem(last=False)
    return feat


# ------------------------------------------------------- pair evaluation

def evaluate_pair(meta_a, meta_b, hashes_a, hashes_b, args):
    dists = []
    for x, y in zip(hashes_a or (), hashes_b or ()):
        if x is None or y is None:
            continue
        dists.append((x ^ y).bit_count())
    vs = None
    if dists:
        matched = sum(1 for d in dists if d <= args.hash_distance)
        vs = {
            "valid": len(dists),
            "matched": matched,
            "frac": matched / len(dists),
            "median": float(np.median(dists)),
        }
    ac = None
    if not args.no_audio and meta_a["has_audio"] and meta_b["has_audio"]:
        fa = get_audio_feature(meta_a["path"], args.audio_max_seconds)
        fb = get_audio_feature(meta_b["path"], args.audio_max_seconds)
        if fa is not None and fb is not None:
            ac = audio_similarity(fa, fb)

    min_valid = max(4, int(round(args.samples * 0.4)))
    v_ok = bool(vs and vs["valid"] >= min_valid and vs["frac"] >= args.video_threshold)
    a_ok = ac is not None and ac >= args.audio_threshold

    verdict = None
    if v_ok:
        if ac is None:
            verdict = "L2-V-no-audio"
        elif a_ok:
            verdict = "L2-AV"
        else:
            verdict = "L2-V-audio-diff"
    elif a_ok:
        if vs is None or vs["valid"] < 4:
            verdict = "L2-A-video-unreadable"
        elif vs["frac"] >= args.weak_video_threshold:
            verdict = "L2-A-weak-video"
    return {"verdict": verdict, "video": vs, "audio": ac}


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# --------------------------------------------------------------- reports

def _fmt_dur(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _fmt_bitrate(bps):
    return f"{bps / 1000:.0f} kbps" if bps else "?"


def grab_jpg(path, t, out_path, width=320):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-v", "error", "-nostdin", "-y", "-ss", f"{t:.3f}", "-i", path,
        "-an", "-sn", "-dn", "-frames:v", "1", "-vf", f"scale={width}:-2",
        "-q:v", "4", str(out_path),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return p.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0


_CSS = """
body { font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif; margin: 24px; background: #f6f7f9; color: #1f2328; }
h1 { font-size: 20px; margin: 0 0 6px; }
.meta { color: #57606a; font-size: 13px; margin-bottom: 14px; line-height: 1.6; }
.legend { background: #fff; border: 1px solid #d0d7de; border-radius: 6px; padding: 10px 14px; font-size: 13px; margin-bottom: 16px; line-height: 1.9; }
table { border-collapse: collapse; width: 100%; background: #fff; }
th, td { border: 1px solid #d0d7de; padding: 8px 10px; vertical-align: top; font-size: 13px; text-align: left; }
th { background: #eef1f4; white-space: nowrap; }
.path { font-family: Consolas, monospace; font-size: 12px; word-break: break-all; }
.small { color: #57606a; font-size: 12px; margin-top: 2px; }
.tag { display: inline-block; padding: 1px 7px; border-radius: 4px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.L2-AV { background: #dafbe1; color: #116329; }
.L2-V-audio-diff, .L2-V-no-audio { background: #ddf4ff; color: #0a5aa8; }
.L2-A-weak-video, .L2-A-video-unreadable { background: #fff8c5; color: #7d4e00; }
.thumbs { display: flex; gap: 4px; margin: 4px 0; }
.thumbs img { width: 132px; height: auto; border: 1px solid #d0d7de; display: block; }
"""


def side_html(m):
    audio = f"{m['acodec']} {m['achannels']}ch" if m["has_audio"] else "无音轨"
    link = html.escape(Path(m["path"]).as_uri())
    return (
        f'<div class="path"><a href="{link}">{html.escape(m["path"])}</a></div>'
        f'<div class="small">{m["width"]}x{m["height"]} · {html.escape(m["vcodec"])} · '
        f'{m["fps"]:.3f} fps · {_fmt_bitrate(m["bitrate"])} · {m["size"] / 1048576:.1f} MB · '
        f'{_fmt_dur(m["duration"])}</div>'
        f'<div class="small">音频: {html.escape(audio)}</div>'
    )


def thumbs_html(thumbs_dir, pid, side, n_frames):
    imgs = []
    for k in range(n_frames):
        if (thumbs_dir / f"{pid}_{side}_{k}.jpg").exists():
            imgs.append(f'<img src="thumbs/{pid}_{side}_{k}.jpg" alt="">')
    return '<div class="thumbs">' + "".join(imgs) + "</div>" if imgs else ""


# ------------------------------------------------------------------ main

def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(
        description="跨两个文件夹查找 L2 级重复视频（同内容、不同编码/分辨率/码率/封装）。只读，不删除任何文件。"
                    "不带文件夹参数运行时，自动取当前目录下的两个子文件夹进行比对。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("folders", nargs="*", help="可选：文件夹 A 文件夹 B；省略时自动取当前目录下仅有的两个子文件夹")
    ap.add_argument("-o", "--output", default="dedup_out", help="输出目录（相对当前目录）")
    ap.add_argument("--dur-tol", type=float, default=1.5, help="时长绝对容差（秒）")
    ap.add_argument("--dur-tol-rel", type=float, default=0.01, help="时长相对容差（比例）")
    ap.add_argument("--samples", type=int, default=24, help="每个视频均匀抽帧数量")
    ap.add_argument("--hash-distance", type=int, default=14, help="单帧 pHash 汉明距离阈值（共 63 位）")
    ap.add_argument("--video-threshold", type=float, default=0.60, help="匹配帧占比阈值")
    ap.add_argument("--weak-video-threshold", type=float, default=0.30, help="音频命中时，画面弱吻合的最低占比")
    ap.add_argument("--audio-threshold", type=float, default=0.55, help="音频特征相关系数阈值")
    ap.add_argument("--audio-max-seconds", type=float, default=1200, help="音频特征最多分析的秒数")
    ap.add_argument("--no-audio", action="store_true", help="关闭音频比对，只比画面（更快）")
    ap.add_argument("--no-thumbs", action="store_true", help="不生成 HTML 抽帧对比图")
    ap.add_argument("--min-duration", type=float, default=5.0, help="忽略短于该时长的视频（秒）")
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 4), help="并行线程数")
    ap.add_argument("--max-candidates", type=int, default=200000, help="候选对数上限，超过则中止")
    ap.add_argument("--ext", default="", help="追加识别为视频的扩展名，如 '.mp4,.xyz'")
    ap.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg 可执行文件路径")
    ap.add_argument("--ffprobe", default="ffprobe", help="ffprobe 可执行文件路径")
    args = ap.parse_args()

    global FFMPEG, FFPROBE
    FFMPEG, FFPROBE = args.ffmpeg, args.ffprobe
    for tool_name, tool_path in ((FFMPEG, args.ffmpeg), (FFPROBE, args.ffprobe)):
        if shutil.which(tool_name) is None and not Path(tool_path).exists():
            ap.error(f"未找到 {tool_path}，请安装 ffmpeg 并加入 PATH，或用 --ffmpeg/--ffprobe 指定完整路径")

    out_dir = Path(args.output).resolve()
    if len(args.folders) == 2:
        root_a, root_b = os.path.abspath(args.folders[0]), os.path.abspath(args.folders[1])
    elif len(args.folders) == 0:
        base = Path.cwd()
        subs = sorted(
            p for p in base.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.resolve() != out_dir
        )
        if len(subs) != 2:
            found = "\n".join(f"  {p}" for p in subs) or "  （无）"
            ap.error(
                f"当前目录 {base} 下应正好有 2 个子文件夹（已排除输出目录 {out_dir}），"
                f"实际找到 {len(subs)} 个：\n{found}\n"
                f"请整理目录，或显式传入两个文件夹路径：python video_dedup_l2.py <文件夹A> <文件夹B>"
            )
        root_a, root_b = str(subs[0]), str(subs[1])
        print(f"自动检测到两个文件夹：\n  A: {root_a}\n  B: {root_b}\n", flush=True)
    else:
        ap.error("位置参数要么省略（自动取当前目录下两个子文件夹），要么正好是 2 个文件夹路径")

    for r in (root_a, root_b):
        if not os.path.isdir(r):
            ap.error(f"文件夹不存在: {r}")
    if os.path.normcase(root_a) == os.path.normcase(root_b):
        ap.error("两个文件夹不能相同")

    out_dir.mkdir(parents=True, exist_ok=True)
    exts = set(VIDEO_EXTS)
    for e in args.ext.split(","):
        e = e.strip().lower()
        if e:
            exts.add(e if e.startswith(".") else "." + e)

    t0 = time.time()
    print(f"A: {root_a}\nB: {root_b}\n输出: {out_dir}\n", flush=True)

    # 1. 盘点
    files_a, err_a = scan_folder(root_a, exts, args.workers, args.min_duration, "A")
    files_b, err_b = scan_folder(root_b, exts, args.workers, args.min_duration, "B")
    print(f"有效视频: A {len(files_a)} 个, B {len(files_b)} 个"
          f"（跳过/无法读取: A {len(err_a)}, B {len(err_b)}）")
    for path, err in (err_a + err_b)[:10]:
        print(f"  [跳过] {path} -> {err}")
    if not files_a or not files_b:
        print("某一侧没有可用视频，结束。")
        return

    # 2. 候选
    pairs = find_candidates(files_a, files_b, args.dur_tol, args.dur_tol_rel)
    print(f"时长容差内候选对: {len(pairs)}", flush=True)
    if len(pairs) > args.max_candidates:
        print(f"候选对 {len(pairs)} 超过上限 {args.max_candidates}，"
              f"请调小 --dur-tol/--dur-tol-rel 或手动调大 --max-candidates 后重试。")
        sys.exit(2)
    if not pairs:
        print("没有时长相近的候选对，结束。")
        _write_empty(out_dir, root_a, root_b, files_a, files_b)
        return

    # 3. 抽帧指纹（只算出现在候选对里的文件）
    needed = {}
    for a, b in pairs:
        needed[a["path"]] = a
        needed[b["path"]] = b
    cache = FrameCache(out_dir / "cache_frames", args.samples)
    print(f"抽帧指纹: {len(needed)} 个文件 x {args.samples} 帧 ...", flush=True)

    def get_hashes(meta):
        h = cache.load(meta)
        if h is not None:
            return meta["path"], h, True
        h = frame_fingerprint(meta["path"], meta["duration"], args.samples)
        cache.save(meta, h)
        return meta["path"], h, False

    hashes = {}
    hits = 0
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(get_hashes, m) for m in needed.values()]
        for fut in as_completed(futs):
            path, h, cached = fut.result()
            hashes[path] = h
            hits += int(cached)
            done += 1
            if done % 20 == 0 or done == len(needed):
                print(f"抽帧指纹 {done}/{len(needed)}（缓存命中 {hits}）", end="\r", flush=True)
    print()

    # 4. 候选对比
    print(f"比对 {len(pairs)} 个候选对"
          + ("（仅画面）..." if args.no_audio else "（画面 + 音频）..."), flush=True)
    accepted = []
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(evaluate_pair, a, b, hashes[a["path"]], hashes[b["path"]], args)
                for a, b in pairs]
        for (a, b), fut in zip(pairs, futs):
            res = fut.result()
            done += 1
            if res["verdict"]:
                accepted.append((a, b, res))
            if done % 20 == 0 or done == len(pairs):
                print(f"比对 {done}/{len(pairs)}（命中 {len(accepted)}）", end="\r", flush=True)
    print()

    # 精确字节相同判定（仅在大小相等时算 sha256）
    for entry in accepted:
        a, b, res = entry
        res["kind"] = "L2-reencoded"
        if a["size"] == b["size"]:
            try:
                if file_sha256(a["path"]) == file_sha256(b["path"]):
                    res["kind"] = "byte-identical"
            except OSError:
                pass

    accepted.sort(key=lambda t: (
        VERDICT_ORDER.get(t[2]["verdict"], 99),
        -(t[2]["video"]["frac"] if t[2]["video"] else -1),
        -(t[2]["audio"] if t[2]["audio"] is not None else -1),
    ))

    # 5. 输出
    thumbs_dir = out_dir / "thumbs"
    thumb_fracs = (0.25, 0.5, 0.75)
    if accepted and not args.no_thumbs:
        print("生成抽帧对比图 ...", flush=True)
        jobs = []
        for idx, (a, b, _res) in enumerate(accepted, 1):
            pid = f"P{idx:04d}"
            for side, meta in (("a", a), ("b", b)):
                for k, frac in enumerate(thumb_fracs):
                    jobs.append((meta["path"], meta["duration"] * frac,
                                 thumbs_dir / f"{pid}_{side}_{k}.jpg"))
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            list(ex.map(lambda j: grab_jpg(*j), jobs))

    csv_path = out_dir / "report.csv"
    html_path = out_dir / "report.html"
    _write_csv(csv_path, accepted)
    _write_html(html_path, root_a, root_b, args, files_a, files_b, pairs, accepted,
                thumbs_dir if not args.no_thumbs else None, len(thumb_fracs))

    matched_a = {a["path"] for a, _b, _r in accepted}
    matched_b = {b["path"] for _a, b, _r in accepted}
    unmatched_a = [m for m in files_a if m["path"] not in matched_a]
    unmatched_b = [m for m in files_b if m["path"] not in matched_b]
    (out_dir / "unmatched_a.txt").write_text(
        "\n".join(m["path"] for m in unmatched_a) + ("\n" if unmatched_a else ""), "utf-8")
    (out_dir / "unmatched_b.txt").write_text(
        "\n".join(m["path"] for m in unmatched_b) + ("\n" if unmatched_b else ""), "utf-8")

    counts = {}
    for _a, _b, res in accepted:
        counts[res["verdict"]] = counts.get(res["verdict"], 0) + 1
    print(f"\n完成，用时 {time.time() - t0:.1f}s")
    print(f"命中重复对: {len(accepted)}")
    for k in sorted(counts, key=lambda k: VERDICT_ORDER.get(k, 99)):
        print(f"  {k}: {counts[k]}")
    print(f"未匹配(仅在各自文件夹): A {len(unmatched_a)}, B {len(unmatched_b)}")
    print(f"报告: {csv_path}\n      {html_path}")
    print(f"未匹配列表: {out_dir / 'unmatched_a.txt'} / unmatched_b.txt")


def _write_empty(out_dir, root_a, root_b, files_a, files_b):
    (out_dir / "report.csv").write_text(
        "pair_id,verdict,kind,video_match_frac,video_matched,video_valid,video_median_hamming,"
        "audio_corr,duration_a,duration_b,a_path,b_path,a_resolution,b_resolution,a_vcodec,b_vcodec,"
        "a_bitrate_kbps,b_bitrate_kbps,a_size_mb,b_size_mb,a_audio,b_audio\n", "utf-8-sig")
    (out_dir / "unmatched_a.txt").write_text(
        "\n".join(m["path"] for m in files_a) + "\n", "utf-8")
    (out_dir / "unmatched_b.txt").write_text(
        "\n".join(m["path"] for m in files_b) + "\n", "utf-8")


def _write_csv(csv_path, accepted):
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "pair_id", "verdict", "kind",
            "video_match_frac", "video_matched", "video_valid", "video_median_hamming", "audio_corr",
            "duration_a", "duration_b", "a_path", "b_path",
            "a_resolution", "b_resolution", "a_vcodec", "b_vcodec",
            "a_bitrate_kbps", "b_bitrate_kbps", "a_size_mb", "b_size_mb", "a_audio", "b_audio",
        ])
        for idx, (a, b, res) in enumerate(accepted, 1):
            vs = res["video"] or {}
            w.writerow([
                f"P{idx:04d}", res["verdict"], res.get("kind", ""),
                f"{vs.get('frac', 0):.3f}", vs.get("matched", ""), vs.get("valid", ""),
                f"{vs.get('median', 0):.1f}",
                "" if res["audio"] is None else f"{res['audio']:.3f}",
                f"{a['duration']:.2f}", f"{b['duration']:.2f}", a["path"], b["path"],
                f"{a['width']}x{a['height']}", f"{b['width']}x{b['height']}",
                a["vcodec"], b["vcodec"],
                f"{a['bitrate'] / 1000:.0f}" if a["bitrate"] else "",
                f"{b['bitrate'] / 1000:.0f}" if b["bitrate"] else "",
                f"{a['size'] / 1048576:.1f}", f"{b['size'] / 1048576:.1f}",
                f"{a['acodec']} {a['achannels']}ch" if a["has_audio"] else "none",
                f"{b['acodec']} {b['achannels']}ch" if b["has_audio"] else "none",
            ])


def _write_html(html_path, root_a, root_b, args, files_a, files_b, pairs, accepted,
                thumbs_dir, n_thumb_frames):
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    parts = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<title>视频去重报告 (L2)</title><style>", _CSS, "</style></head><body>",
        "<h1>跨文件夹 L2 级重复视频报告</h1>",
        "<div class='meta'>",
        f"A: {html.escape(root_a)}<br>B: {html.escape(root_b)}<br>",
        f"生成时间: {now} · 时长容差 ±{args.dur_tol:.1f}s / ±{args.dur_tol_rel * 100:.1f}% · "
        f"抽帧 {args.samples} · pHash 距离阈值 {args.hash_distance} · "
        f"画面匹配阈值 {args.video_threshold:.2f} · 音频相关阈值 {args.audio_threshold:.2f}",
        " · 音频比对已关闭" if args.no_audio else "",
        f"<br>扫描: A {len(files_a)} 个视频 · B {len(files_b)} 个视频 · "
        f"时长候选对 {len(pairs)} · 命中 {len(accepted)} 对",
        "</div>",
        "<div class='legend'>判定说明："
        "<span class='tag L2-AV'>L2-AV</span> 画面与音频均吻合（高置信）；"
        "<span class='tag L2-V-no-audio'>L2-V-no-audio</span> 画面吻合、至少一侧无音轨；"
        "<span class='tag L2-V-audio-diff'>L2-V-audio-diff</span> 画面吻合但音频不吻合（可能换过配音/配乐）；"
        "<span class='tag L2-A-weak-video'>L2-A-weak-video</span> 音频高度吻合、画面弱吻合（需人工复核）；"
        "<span class='tag L2-A-video-unreadable'>L2-A-video-unreadable</span> 音频吻合、画面无法比对。"
        " kind 为 byte-identical 表示两文件字节完全相同。</div>",
    ]
    if not accepted:
        parts.append("<p>未发现重复对。</p>")
    else:
        parts.append(
            "<table><tr><th>#</th><th>判定</th><th>画面 (匹配帧 / pHash)</th><th>音频相关</th>"
            "<th>A 文件夹</th><th>B 文件夹</th><th>抽帧对比 (25% / 50% / 75%)</th></tr>"
        )
        for idx, (a, b, res) in enumerate(accepted, 1):
            pid = f"P{idx:04d}"
            vs = res["video"]
            if vs:
                v_txt = f"{vs['matched']}/{vs['valid']} 帧 ({vs['frac'] * 100:.0f}%)<br>中位距离 {vs['median']:.0f}"
            else:
                v_txt = "无可用帧"
            a_txt = "—（未检测/无音轨）" if res["audio"] is None else f"{res['audio']:.2f}"
            kind_txt = ""
            if res.get("kind") == "byte-identical":
                kind_txt = "<div class='small'>字节完全相同</div>"
            thumbs_cell = ""
            if thumbs_dir is not None:
                ta = thumbs_html(thumbs_dir, pid, "a", n_thumb_frames)
                tb = thumbs_html(thumbs_dir, pid, "b", n_thumb_frames)
                if ta or tb:
                    thumbs_cell = ("<div class='small'>A</div>" + ta + "<div class='small'>B</div>" + tb)
            parts.append(
                f"<tr><td>{pid}</td>"
                f"<td><span class='tag {res['verdict']}'>{res['verdict']}</span>{kind_txt}</td>"
                f"<td>{v_txt}</td><td>{a_txt}</td>"
                f"<td>{side_html(a)}</td><td>{side_html(b)}</td>"
                f"<td>{thumbs_cell}</td></tr>"
            )
        parts.append("</table>")
    parts.append("</body></html>")
    html_path.write_text("".join(parts), "utf-8")


if __name__ == "__main__":
    main()
