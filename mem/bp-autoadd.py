#!/usr/bin/env python3
"""自动发现本机的 AI 工具数据，并把新位置写进适配器清单。

做三件事：
  1. 扫常见应用数据目录（home 下的隐藏目录、.config、.local/share、
     macOS 的 Application Support、Windows 的 AppData）
  2. 对每个 sqlite 试所有适配器的 detect（含插件里的通用适配器），
     对每个"一堆 jsonl"的目录试目录型适配器
  3. 命中且还没登记的，写进 ~/.batonpass/adapters/paths.json

用法：
  bp-autoadd.py --dry-run     只看会加什么，不落盘
  bp-autoadd.py               落盘
  bp-autoadd.py --quiet       给定时任务用，只在有新增时打印
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import sys
import time

HOME = os.path.expanduser("~")
MANIFEST = os.path.join(HOME, ".batonpass", "adapters", "paths.json")
STATE = os.path.join(HOME, ".batonpass", "adapters", ".autoadd.json")

ROOT_CANDIDATES = [
    os.path.join(HOME, ".config"),
    os.path.join(HOME, ".local", "share"),
    os.path.join(HOME, "Library", "Application Support"),
    os.path.join(HOME, "AppData", "Roaming"),
    os.path.join(HOME, "AppData", "Local"),
]

SKIP_DIR = {
    "node_modules", ".git", "__pycache__", "Cache", "Caches", "cache", "caches",
    "GPUCache", "Code Cache", "DawnGraphiteCache", "DawnWebGPUCache", "ShaderCache",
    "GrShaderCache", "Service Worker", "IndexedDB", "Local Storage",
    "Session Storage", "Crashpad", "Crash Reports", "logs", "log", "tmp", "temp",
    "Backups", "Extensions", "extensions", "skills", "plugins", ".venv", "venv",
    "dist", "build", "site-packages", "site-packages3", "bin", "obj", "target",
}

SKIP_NAME_FRAG = (
    "cookies", "history", "web data", "places", "login data", "top sites",
    "favicons", "shortcuts", "network persistent", "trust tokens", "dips",
    "cache", "index.db", "fts", "backup", "wal", "shm", "temp",
)

# 这些路径下的库八成是测试/缓存，不是真的对话库
SKIP_PATH_FRAG = (
    "/.config/alma/", "/.batonpass/", "/scratch/", "/test/", "/tests/",
    "batonpass-test", "/fixtures/", "/fixture/", "/sample", "/tmp/", "/temp/",
    "/.Trash/", "/node_modules/", "/site-packages/",
)

MAX_FILE = 800 * 1024 * 1024      # 单个库不超过 800MB
MAX_FILES = 250                   # 一次最多试这么多个库
MAX_SECONDS = 45


def load_manifest():
    try:
        d = json.load(open(MANIFEST, encoding="utf-8"))
        if isinstance(d, list):
            d = {"files": d}
    except (OSError, ValueError):
        d = {}
    d.setdefault("files", [])
    d.setdefault("dirs", [])
    return d


def known_paths():
    """batonpass discover 已经认识的路径，别重复添加。"""
    try:
        import subprocess
        out = subprocess.run(["batonpass", "discover", "--json"],
                             capture_output=True, timeout=120).stdout
        data = json.loads(out or b"[]")
        items = data if isinstance(data, list) else (data.get("sources") or [])
        return {os.path.realpath(s.get("path", "")) for s in items if s.get("path")}
    except Exception:
        return set()


def skipped_path(path):
    low = path.lower()
    return any(f in low for f in SKIP_PATH_FRAG)


def looks_like_db(name):
    low = name.lower()
    if any(f in low for f in SKIP_NAME_FRAG):
        return False
    return low.endswith((".db", ".sqlite", ".sqlite3", ".db3"))


def scan_files(deadline):
    seen = 0
    for root in ROOT_CANDIDATES:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if time.time() > deadline or seen >= MAX_FILES:
                return
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIR and not d.startswith(".")]
            for fn in filenames:
                if not looks_like_db(fn):
                    continue
                p = os.path.join(dirpath, fn)
                if skipped_path(p):
                    continue
                try:
                    if os.path.getsize(p) > MAX_FILE:
                        continue
                except OSError:
                    continue
                seen += 1
                yield p
                if seen >= MAX_FILES:
                    return


def scan_home_dotdirs(deadline=None):
    """~/.foo/... 里有一堆 jsonl 的目录（Claude Code、Codex、Continue…）。

    限深度 3、限文件数、限时间——家目录的隐藏目录有的很大，不能无脑 rglob。"""
    out = []
    skip = {"Library", ".Trash", "Applications", "Documents", "Downloads", "Movies",
            "Music", "Pictures", "Desktop", "Public"}
    for name in sorted(os.listdir(HOME)):
        if not name.startswith(".") or name in (".", ".."):
            continue
        if name in ("." + x for x in skip):
            continue
        if deadline and time.time() > deadline:
            break
        root = os.path.join(HOME, name)
        if not os.path.isdir(root):
            continue
        found = 0
        for dirpath, dirnames, filenames in os.walk(root):
            if deadline and time.time() > deadline:
                break
            if dirpath.count(os.sep) - root.count(os.sep) >= 3:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIR and not d.startswith(".")]
            found += sum(1 for f in filenames if f.endswith(".jsonl"))
            if found >= 3:
                out.append(root)
                break
    return out


CHAT_TABLE_HINT = ("message", "chat", "conversation", "dialog", "thread", "session")


def quick_shape(path):
    """便宜的第一道筛：库里有没有"像对话"的表名。没有就直接跳过，不开适配器。"""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=2)
        try:
            names = [r[0].lower() for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
        finally:
            con.close()
    except sqlite3.Error:
        return False
    if not names:
        return False
    return any(any(h in n for h in CHAT_TABLE_HINT) for n in names)


def score_db(path, adapters):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    best = None
    try:
        for name, cls in adapters.items():
            try:
                score, why = cls.detect(con)
            except Exception:
                continue
            if score and (best is None or score > best[0]):
                best = (score, name, why)
        if best:
            # 空库不算（只有表结构、没有会话的测试库/新装库）
            try:
                sess = list(best and adapters[best[1]].sessions(con))[:5]
            except Exception:
                sess = []
            if not sess:
                best = None
    finally:
        con.close()
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--daily", action="store_true",
                    help="20 小时内跑过就跳过（给 5 分钟同步循环用）")
    args = ap.parse_args()

    if args.daily:
        try:
            if time.time() - os.path.getmtime(STATE) < 20 * 3600:
                return 0
        except OSError:
            pass

    from batonpass.archive import adapters as A   # noqa: E402

    deadline = time.time() + MAX_SECONDS
    man = load_manifest()
    known = known_paths()
    have_files = {os.path.realpath(os.path.expanduser(p)) for p in man["files"]}
    have_dirs = {os.path.realpath(os.path.expanduser(d.get("path", ""))) for d in man["dirs"]}

    added, seen = [], 0

    for path in scan_files(deadline):
        rp = os.path.realpath(path)
        if rp in known or rp in have_files:
            continue
        if time.time() > deadline or not quick_shape(rp):
            continue
        best = score_db(rp, A.ADAPTERS)
        if not best:
            continue
        score, name, why = best
        if score < 0.6:          # 专用适配器 0.9+，通用兜底 0.55-0.6
            continue
        seen += 1
        man["files"].append(path)
        have_files.add(rp)
        added.append(("db", path, name, score))

    dotdirs = scan_home_dotdirs(deadline)
    for d in dotdirs:
        rp = os.path.realpath(d)
        if rp in known or rp in have_dirs:
            continue
        best = None
        for name, cls in A.ADAPTERS.items():
            fn = getattr(cls, "detect_dir", None)
            if not fn:
                continue
            try:
                score, why = fn(d)
            except Exception:
                continue
            if score and (best is None or score > best[0]):
                best = (score, name, why)
        if best and best[0] >= 0.6:
            man["dirs"].append({"path": d, "adapter": best[1], "glob": "*.jsonl"})
            have_dirs.add(rp)
            added.append(("dir", d, best[1], best[0]))

    if not args.quiet or added:
        print("扫描到 %d 个库 / %d 个目录，新增 %d 个数据源" % (seen, len(dotdirs), len(added)))
        for kind, path, name, score in added:
            print("  + [%s] %s  (%.2f)" % (kind, path, score))
    if not added:
        if not args.dry_run:
            try:
                os.makedirs(os.path.dirname(STATE), exist_ok=True)
                json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                           "added": 0}, open(STATE, "w"))
            except OSError:
                pass
        return 0
    if args.dry_run:
        print("（dry-run，没有写盘）")
        return 0
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    json.dump(man, open(MANIFEST, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "added": len(added)}, open(STATE, "w"))
    print("已写入 %s" % MANIFEST)
    return 0


if __name__ == "__main__":
    sys.exit(main())
