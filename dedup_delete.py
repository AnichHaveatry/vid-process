#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 dedup_out/report.csv 交互式删除一侧的重复视频。

用法：把本脚本和 video_dedup_l2.py 放在同一目录，先跑完 video_dedup_l2.py，再运行
    python dedup_delete.py
默认读取 dedup_out/report.csv，提示选择删除哪一侧：
  [A] a_path -> 删除文件夹 A 中与 B 重复的文件
  [B] b_path -> 删除文件夹 B 中与 A 重复的文件
列出待删文件并输入 yes 确认后才会真正删除（不可恢复），
删除文件列表会保存为 dedup_out/deleted_a.txt 或 dedup_out/deleted_b.txt。

可选参数：
  --report <路径>   指定 report.csv（默认 dedup_out/report.csv）
  --dry-run         只列出将删除的文件和总大小，不实际删除
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from pathlib import Path


def _size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0


def ask(prompt):
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        sys.exit(0)


def stat_paths(paths):
    exist = [p for p in paths if os.path.isfile(p)]
    total = sum(os.path.getsize(p) for p in exist)
    return exist, len(paths) - len(exist), total


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(
        description="按 report.csv 交互式删除一侧的重复视频。永久删除，删除前需输入 yes 确认。",
    )
    ap.add_argument("--report", default=str(Path("dedup_out") / "report.csv"),
                    help="report.csv 路径（相对当前目录）")
    ap.add_argument("--dry-run", action="store_true", help="只列出将删除的文件，不实际删除")
    args = ap.parse_args()

    report = Path(args.report).resolve()
    if not report.is_file():
        print(f"找不到报告文件: {report}")
        print("请先运行 video_dedup_l2.py 生成 dedup_out/report.csv，或用 --report 指定路径。")
        return 1

    with open(report, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f)
                if (r.get("a_path") or "").strip() and (r.get("b_path") or "").strip()]
    if not rows:
        print("报告中没有重复对，无需删除。")
        return 0

    a_paths = sorted({r["a_path"] for r in rows})
    b_paths = sorted({r["b_path"] for r in rows})
    a_exist, a_missing, a_size = stat_paths(a_paths)
    b_exist, b_missing, b_size = stat_paths(b_paths)

    counts = {}
    for r in rows:
        v = r.get("verdict", "") or "(空)"
        counts[v] = counts.get(v, 0) + 1

    print(f"报告: {report}")
    print(f"重复对: {len(rows)}（" + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + "）")
    print(f"  A 侧 a_path: {len(a_exist)} 个文件存在" + (f"，{a_missing} 个已不存在" if a_missing else "")
          + f"，共 {_size(a_size)}")
    print(f"  B 侧 b_path: {len(b_exist)} 个文件存在" + (f"，{b_missing} 个已不存在" if b_missing else "")
          + f"，共 {_size(b_size)}")
    print()

    while True:
        choice = ask("要删除哪一侧的重复文件？ [A] a_path  [B] b_path  [Q] 退出: ").strip().lower()
        if choice in ("q", "quit", "exit"):
            print("已取消，未删除任何文件。")
            return 0
        if choice in ("a", "b"):
            break
        print("请输入 A、B 或 Q。")

    side = choice
    label = f"{side}_path"
    paths, total = (a_exist, a_size) if side == "a" else (b_exist, b_size)
    if not paths:
        print(f"{label} 对应的文件全部不存在，无需删除。")
        return 0

    print(f"\n{'将列出' if args.dry_run else '将永久删除'} {label} 侧 {len(paths)} 个文件（{_size(total)}）：")
    for p in paths:
        print("  " + p)

    if args.dry_run:
        print("\n--dry-run：未删除任何文件。")
        return 0

    print("\n此操作不可恢复！")
    if ask(f"确认永久删除以上 {len(paths)} 个文件，请输入 yes: ").strip().lower() != "yes":
        print("已取消，未删除任何文件。")
        return 0

    deleted, failed, freed = [], [], 0
    for p in paths:
        try:
            sz = os.path.getsize(p)
            os.remove(p)
            deleted.append(p)
            freed += sz
        except FileNotFoundError:
            failed.append((p, "文件已不存在"))
        except OSError as e:
            failed.append((p, str(e)))

    list_file = report.parent / f"deleted_{side}.txt"
    header = (f"# 删除时间: {time.strftime('%Y-%m-%d %H:%M:%S')}  侧: {label}  "
              f"文件数: {len(deleted)}  释放空间: {_size(freed)}\n")
    list_file.write_text(header + "\n".join(deleted) + ("\n" if deleted else ""), "utf-8")

    print(f"\n完成：已删除 {len(deleted)} 个文件，释放 {_size(freed)}。")
    if failed:
        print(f"失败/跳过 {len(failed)} 个：")
        for p, err in failed:
            print(f"  {p} -> {err}")
    print(f"删除文件列表已保存: {list_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
