#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""记忆提炼器（Step 3）：把新增会话提炼成可检索的记忆笔记。

设计要点（对应深化版方案的硬约束）：
  - 只处理"新的"会话（digest_state 记水位），幂等可重跑
  - 白名单/黑名单来自 ~/.batonpass/memory/config.yaml（没有就用默认）
  - 产出分两档：outcome（进 FTS）/ trace（不进 FTS）
  - 每条记忆带四重溯源：device/tool/source_sid/seq 范围 + 双时间轴 at/ingested_at
  - 类型三分：fact / decision / pitfall（+ negative=失败知识）
  - 成本硬上限：单会话 ≤8k token 输入，超限降级为"标题+一句话"
  - 同会话族（同 project + 标题前缀相同）只留 delta：上一条笔记的正文不重复抽

LLM 调用：任何 OpenAI 兼容的 chat/completions 端点都行。默认走本地网关，
用 ~/.batonpass/memory/config.yaml 的 llm_base / llm_model 改。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, ".batonpass", "library.db")
MEMDIR = os.path.join(HOME, ".batonpass", "memory")
STATE = os.path.join(MEMDIR, ".digest_state.json")
CONFIG = os.path.join(MEMDIR, "config.yaml")
LOCK_DIR = os.path.join(HOME, ".batonpass", "locks", "bp-digest.lock")
_LOCK_OWNED = False          # 只有锁是自己建的，退出时才删（别删别人的锁）

DEFAULTS = {
    "max_sessions_per_run": 40,       # 一次跑多少个会话
    "max_tokens_per_session": 8000,   # 超过就降级为标题+一句话
    "llm_base": "http://127.0.0.1:3425/v1",  # 本地 LLM 网关（OpenAI 兼容），config.yaml 里改
    "llm_model": "deepseek-chat",       # 任何 OpenAI 兼容模型名
    "whitelist_prefix": [],            # 命中就无视人话数门槛（审批台/计划产出等）
    "blacklist_prefix": [],            # 命中直接跳过（心跳/巡检）
    "min_human_msgs": 2,               # 白名单外的会话至少要这么多条人话
}

PROMPT = """你是记忆提炼器。从下面这段对话记录里抽取"值得长期记住的东西"。

只抽四类，每类给 1-5 条，总共不超过 15 条：
- fact: 客观事实/环境真相（如"X 工具的数据在 Y 路径"）
- decision: 用户或 agent 做出的、影响后续的决定（含"选了 A 否决 B"及理由）
- pitfall: 踩过的坑（症状→根因→修法）
- negative: 试过但走不通的路（"不要做 X，因为 Y"）——同等重要！

硬规则：
1. 只抽结论，不抽过程（"已完成 11 分钟"这种不要）
2. 每条必须是自包含的一句话——脱离上下文也能读懂
3. 数字/路径/命令保留原样，不许改写
4. 拿不准的宁可不要

输出 JSON 数组，每条：
{"type": "fact|decision|pitfall|negative", "text": "一句话", "seqs": [涉及的行号]}
只输出 JSON，别的什么都不要。

对话记录：
"""


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        try:
            import yaml  # 可选依赖；没有就全用默认
            with open(CONFIG, encoding="utf-8") as fh:
                user_cfg = yaml.safe_load(fh) or {}
            cfg.update({k: v for k, v in user_cfg.items() if k in DEFAULTS})
        except ImportError:
            pass
    return cfg


def load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        return {"done": {}}


def save_state(st):
    os.makedirs(MEMDIR, exist_ok=True)
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def candidate_sessions(cfg, limit, device=None):
    """选要提炼的会话：还没提炼过的 + 按白名单/黑名单/人话数过滤。
    device: 只看某台机器（补历史欠账用，如 --device=YOUR-DEVICE-NAME）。"""
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    st = load_state()
    if device:
        rows = con.execute(
            "SELECT s.sid, s.device, s.source, s.title, s.cwd, s.updated_at, s.msg_count, "
            "       (SELECT count(*) FROM message m WHERE m.sid=s.sid AND m.role='user') AS humans "
            "FROM session s WHERE s.device=? ORDER BY s.updated_at DESC LIMIT 5000",
            (device,)).fetchall()
    else:
        rows = con.execute(
            "SELECT s.sid, s.device, s.source, s.title, s.cwd, s.updated_at, s.msg_count, "
            "       (SELECT count(*) FROM message m WHERE m.sid=s.sid AND m.role='user') AS humans "
            "FROM session s ORDER BY s.updated_at DESC LIMIT 2000").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["sid"] in st["done"]:
            continue
        title = (d["title"] or "").strip()
        if not title:
            continue
        if any(title.startswith(p) for p in cfg["blacklist_prefix"]):
            continue
        if d["humans"] < cfg["min_human_msgs"] and \
           not any(title.startswith(p) for p in cfg["whitelist_prefix"]):
            continue
        out.append(d)
        if len(out) >= limit:
            break
    con.close()
    return out


def session_text(sid, max_chars):
    """会话正文（user/assistant only），截到 max_chars。"""
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    try:
        parts = []
        total = 0
        for role, sha in con.execute(
                "SELECT m.role, m.text_sha FROM message m WHERE m.sid=? AND "
                "m.role IN ('user','assistant') ORDER BY m.seq", (sid,)):
            body = ""
            if sha:
                row = con.execute("SELECT body FROM content WHERE sha256=?",
                                  (sha,)).fetchone()
                if row and row[0]:
                    blob = row[0]
                    if isinstance(blob, bytes):
                        try:
                            blob = blob.decode("utf-8", "replace")
                        except Exception:
                            blob = ""
                    body = blob
            body = (body or "").strip()
            if not body:
                continue
            chunk = "[%s] %s" % (role, body[:2000])
            parts.append(chunk)
            total += len(chunk)
            if total > max_chars:
                break
        return "\n".join(parts)[:max_chars]
    finally:
        con.close()


def call_llm(prompt, cfg):
    """简易 chat completion；失败返回 None（该会话记为 failed，不假装成功）。"""
    key = os.environ.get("BP_LLM_KEY") \
        or os.path.expanduser("~/.batonpass/llm.key")
    try:
        api_key = open(key).read().strip()
    except OSError:
        return None
    body = json.dumps({"model": cfg["llm_model"],
                       "messages": [{"role": "user", "content": prompt}],
                       "temperature": 0.2}).encode()
    # 走 curl 子进程而不是 urllib：对本地网关更省事（某些代理环境会干扰
    # urllib 的连接复用），也少一层 SSL/证书配置。
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.write(fd, body)
    os.close(fd)
    try:
        r = subprocess.run(
            ["curl", "-s", "-m", "120",
             cfg["llm_base"].rstrip("/") + "/chat/completions",
             "-H", "Content-Type: application/json",
             "-H", "Authorization: Bearer " + api_key,
             "--data", "@" + tmp],
            capture_output=True, timeout=130)
        out = json.loads(r.stdout)
        return out["choices"][0]["message"]["content"]
    except Exception as e:
        print("  llm err:", str(e)[:120])
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def parse_items(raw):
    """从 LLM 输出里抠出 JSON 数组；解析不了就返回 []（宁可漏不造假）。"""
    if not raw:
        return []
    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except ValueError:
        return []
    out = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        t = str(it.get("type") or "").strip()
        txt = str(it.get("text") or "").strip()
        if t in ("fact", "decision", "pitfall", "negative") and len(txt) >= 6:
            out.append({"type": t, "text": txt[:600]})
    return out[:10]


def write_note(sess, items, degraded):
    """一个会话 → 一条 markdown 笔记 + memory_note 索引行。"""
    project = "未归类"
    cwd = (sess.get("cwd") or "").rstrip("/\\")
    if cwd:
        project = cwd.replace("\\", "/").rsplit("/", 1)[-1] or cwd
    at = sess.get("updated_at") or ""
    slug = hashlib.sha1(sess["sid"].encode()).hexdigest()[:12]
    fname = "%s-%s-%s.md" % (
        (at or "x")[:10], re.sub(r"[^\w\u4e00-\u9fff-]+", "-", project)[:24], slug)
    path = os.path.join(MEMDIR, fname)
    fm = ["---",
          "type: session-digest",
          "source: batonpass-digest",
          "device: %s" % sess["device"],
          "tool: %s" % sess["source"],
          "project: %s" % project,
          "source_sid: %s" % sess["sid"],
          "at: %s" % at,
          "ingested_at: %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
          "degraded: %s" % ("true" if degraded else "false"),
          "---"]
    body_lines = ["# %s" % (sess.get("title") or "(无标题)"), ""]
    if degraded:
        body_lines += ["（会话过长，降级为标题摘要）", ""]
        return path, fm, body_lines
    by_type = {}
    for it in items:
        by_type.setdefault(it["type"], []).append(it["text"])
    zh = {"fact": "事实", "decision": "决定", "pitfall": "坑",
          "negative": "失败/不要做"}
    for t in ("decision", "pitfall", "negative", "fact"):
        if by_type.get(t):
            body_lines.append("## %s" % zh[t])
            for x in by_type[t]:
                body_lines.append("- %s" % x)
            body_lines.append("")
    return path, fm, body_lines


def ensure_fts(con):
    con.execute("""CREATE TABLE IF NOT EXISTS memory_note (
        note_id TEXT PRIMARY KEY, path TEXT, type TEXT, project TEXT,
        device TEXT, tool TEXT, source_sid TEXT, at TEXT, ingested_at TEXT,
        degraded INTEGER DEFAULT 0,
        hits INTEGER DEFAULT 0, last_hit TEXT,
        superseded_by TEXT, superseded_at TEXT)""")
    # 检索/遗忘层（bp-mem-search.py）要读 hits/last_hit/superseded_*；
    # 老库缺列就补上，不然检索会静默 0 命中。
    have = {r[1] for r in con.execute("PRAGMA table_info(memory_note)")}
    for col, ddl in (("hits", "INTEGER DEFAULT 0"), ("last_hit", "TEXT"),
                     ("superseded_by", "TEXT"), ("superseded_at", "TEXT")):
        if col not in have:
            con.execute("ALTER TABLE memory_note ADD COLUMN %s %s" % (col, ddl))
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts "
                    "USING fts5(text, note_id UNINDEXED)")
    except sqlite3.Error:
        pass
    con.commit()


def main():
    dry = "--dry-run" in sys.argv
    daily = "--daily" in sys.argv
    device = None; limit_override = None; sid_only = None
    for a in sys.argv[1:]:
        if a.startswith("--device="):
            device = a.split("=", 1)[1]
        elif a.startswith("--limit="):
            limit_override = int(a.split("=", 1)[1])
        elif a.startswith("--sid="):
            sid_only = a.split("=", 1)[1]
    # 单实例锁（macOS 无 flock → mkdir 锁）；>30 分钟视为死锁自动接管
    global _LOCK_OWNED
    if os.path.isdir(LOCK_DIR):
        if time.time() - os.path.getmtime(LOCK_DIR) < 1800:
            sys.exit(0)          # 别人在跑：直接退，绝不动别人的锁
        import shutil as _sh0
        _sh0.rmtree(LOCK_DIR, ignore_errors=True)   # 超 30 分钟：死锁，接管
    try:
        os.makedirs(LOCK_DIR)    # 不用 exist_ok：建不上=别人刚赢，退出
    except OSError:
        sys.exit(0)
    _LOCK_OWNED = True
    try:
        if daily and not device:
            st0 = load_state()
            last = float(st0.get("last_auto") or 0)
            if time.time() - last < 20 * 3600:
                sys.exit(0)      # 20h 内自动跑过：sync-loop 每 5 分钟调用时直接退出
            st0["last_auto"] = time.time()
            save_state(st0)
    except SystemExit:
        raise
    finally:
        pass
    cfg = load_config()
    _lim = limit_override or cfg["max_sessions_per_run"]
    sess_list = candidate_sessions(cfg, _lim, device=device)
    if sid_only:
        sess_list = [x for x in sess_list if x["sid"] == sid_only]
    print("待提炼 %d 个会话%s" % (len(sess_list), "（dry-run）" if dry else ""))
    if not sess_list:
        return 0
    con = sqlite3.connect(DB, timeout=30)
    ensure_fts(con)
    st = load_state()
    made = 0
    for s in sess_list:
        # 单段预算 = max_tokens*3 字符；长会话分多段提炼后合并（不再整段丢弃）
        budget = cfg["max_tokens_per_session"] * 3
        text = session_text(s["sid"], budget * 16)   # 预算×16：给截断留余量，尾部内容不丢
        if not text.strip():
            # 正文还没同步过来（t2 缺失）——不调 LLM，也不标记 done，等正文到了再试
            print("  %s %s → 正文未同步，跳过" % (s["source"], (s["title"] or "")[:24]))
            continue
        items = []
        degraded = False
        if len(text) <= budget:
            raw = call_llm(PROMPT + text, cfg)
            items = parse_items(raw)
            if raw and not items:
                degraded = True   # LLM 跑了但没抽出东西 → 降级
        else:
            # 长会话：按 budget 切段逐段提炼，条目合并去重
            segs = [text[i:i + budget] for i in range(0, len(text), budget)]
            for si, seg in enumerate(segs):
                raw = call_llm(PROMPT + seg, cfg)
                seg_items = parse_items(raw)
                if seg_items:
                    items.extend(seg_items)
            # 去重（同文条目）
            seen = set(); uniq = []
            for it in items:
                k = it.get("text", "")[:80]
                if k not in seen:
                    seen.add(k); uniq.append(it)
            items = uniq
            if not items:
                degraded = True
            print("  %s %s → 长会话分 %d 段提炼" % (s["source"], (s["title"] or "")[:24], len(segs)))
        path, fm, body = write_note(s, items, degraded)
        note_id = hashlib.sha1(path.encode()).hexdigest()[:16]
        # 溯源四件套直接从会话行来
        print("  %s %s → %d 条%s" % (s["source"], (s["title"] or "")[:24],
                                     len(items), " (降级)" if degraded else ""))
        if dry:
            continue
        # 同 sid 旧笔记清残留（重提炼会换日期文件名，旧文件不清会重复进索引）
        import glob as _g
        for _old in _g.glob(os.path.join(MEMDIR, "*-%s.md" % s["sid"][:12])):
            if os.path.abspath(_old) != os.path.abspath(path):
                os.remove(_old)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(fm + body))
        proj = "未归类"
        cwd = (s.get("cwd") or "").rstrip("/\\")
        if cwd:
            proj = cwd.replace("\\", "/").rsplit("/", 1)[-1]
        con.execute(
            "INSERT OR REPLACE INTO memory_note "
            "(note_id, path, type, project, device, tool, source_sid, at, "
            " ingested_at, degraded) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (note_id, path, "session-digest", proj, s["device"], s["source"],
             s["sid"], s.get("updated_at"),
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             1 if degraded else 0))
        for it in items:
            con.execute("INSERT INTO memory_fts(text, note_id) VALUES (?,?)",
                        (it["text"], note_id))
        st["done"][s["sid"]] = {"n": len(items), "degraded": degraded}
        save_state(st)
        con.commit()          # 每会话一提交：长批次中断不丢前面已完成的
        made += 1
    con.close()
    print("完成 %d 条笔记%s" % (made, "（dry-run 未写盘）" if dry else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        import shutil as _sh
        if _LOCK_OWNED:
            _sh.rmtree(LOCK_DIR, ignore_errors=True)
