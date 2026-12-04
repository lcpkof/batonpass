#!/usr/bin/env python3
"""batonpass 记忆检索 v3 —— Step 4 检索 + Step 5 遗忘。

用法：
    bp-mem-search.py <query> [-n 5] [--expand] [--device X] [--tool Y] [--project P]
    bp-mem-search.py --random 3       # 每日抽检
    bp-mem-search.py --forget          # 遗忘任务（接 cron/sync-loop）

管线：jieba 分词 → 别名扩展 → 每词候选池 → IDF 两遍加权（词长×IDF +
标题加成 + 覆盖分）→ 命中回写 hits/last_hit → 冷记忆降权 → superseded 排除。
"""
import sqlite3, os, json, argparse, re, math, subprocess, tempfile

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, ".batonpass", "library.db")
POOL_LIMIT = 80          # 每词候选池上限（与 n 解耦）
COLD_DAYS = 90           # 超过且 hits=0 的记忆降权（Step 5）
COLD_PENALTY = 0.45      # 冷记忆分数乘数

try:
    import jieba
    _seg = lambda q: jieba.cut(q, cut_all=False)
except ImportError:
    _seg = lambda q: re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_.\-]{2,}", q)

ALIASES = {"zhanlu": ["湛卢"], "湛卢": ["zhanlu"], "z-code": ["zcode"], "zcode": ["z-code"]}
STOP = {"的", "了", "吗", "呢", "怎么", "如何", "为什么", "是什么", "什么", "哪些",
        "在", "是", "和", "与", "跟", "把", "被", "有", "没", "不", "给", "用",
        "上", "下", "里", "中", "都", "还", "又", "才", "会", "能", "要",
        "the", "a", "an", "is", "are", "how", "what", "why", "which", "to",
        "for", "of", "in", "on", "at", "my", "me", "do", "did"}
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def tokenize(q):
    base = [t.strip() for t in _seg(q) if t.strip()]
    expanded = list(base)                    # 独立列表：别名互指时往 base 加会无限循环
    for t in base:
        for v in ALIASES.get(t.lower(), []):
            expanded.append(v)
    seen, out = set(), []
    for t in expanded:
        tl = t.lower()
        if tl in STOP or len(t) < 2 or tl in seen:
            continue
        seen.add(tl)
        out.append((t, bool(CJK_RE.search(t))))
    return out


def _term_cond(term, is_cjk):
    """词 → (SQL, args, 权重)。"""
    if is_cjk:
        return "f.text LIKE ?", ["%%%s%%" % term], float(len(term))
    if len(term) >= 3:
        return ("f.rowid IN (SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?)",
                ['"%s"' % term.replace('"', "")], 1.5)
    if len(term) == 2:
        return "lower(f.text) LIKE ?", ["%%%s%%" % term.lower()], 1.0
    return None, None, None


def expand_query(q):
    """LLM 查询扩展（本地网关 curl；失败返回空）。"""
    try:
        api_key = open(os.environ.get("BP_LLM_KEY")
                       or os.path.join(HOME, ".batonpass", "llm.key")).read().strip()
    except OSError:
        return ""
    prompt = ("你在为记忆库做检索查询扩展。下面是一个用户问题，输出一行空格分隔的 5-10 个检索词："
              "问题核心概念 + 它们在工作笔记里可能出现的写法（同义词/英文/文件名/别名）。"
              "只输出词。\n问题：" + q)
    body = json.dumps({"model": os.environ.get("BP_LLM_MODEL", "deepseek-chat"),
                       "messages": [{"role": "user", "content": prompt}],
                       "temperature": 0.2}).encode()
    fd, tmp = tempfile.mkstemp(suffix=".json"); os.write(fd, body); os.close(fd)
    try:
        base = os.environ.get("BP_LLM_BASE", "http://127.0.0.1:3425/v1").rstrip("/")
        r = subprocess.run(["curl", "-s", "-m", "60", base + "/chat/completions",
                            "-H", "Content-Type: application/json",
                            "-H", "Authorization: Bearer " + api_key,
                            "--data-binary", "@" + tmp], capture_output=True, timeout=70)
        try:
            return json.loads(r.stdout)["choices"][0]["message"]["content"].strip()
        except Exception:
            return ""
    except Exception:
        return ""
    finally:
        os.remove(tmp)


def search(q, n=5, device=None, tool=None, typ=None, project=None, expand=False):
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    if expand:
        ex = expand_query(q)
        if ex:
            q = q + " " + ex
    terms = tokenize(q)
    if not terms:
        return []
    # 候选池（superseded 的不进池——Step 5 核心规则之一）
    pool = {}
    for term, is_cjk in terms:
        c, a, _w = _term_cond(term, is_cjk)
        if not c:
            continue
        if c.startswith("f.rowid IN"):
            c = c.replace("MATCH ?", "MATCH ? LIMIT 40")
        sql = ("SELECT f.text, n.note_id, n.type, n.project, n.device, n.tool, "
               "n.source_sid, n.at, n.path, n.hits, n.last_hit, n.superseded_by "
               "FROM memory_fts f JOIN memory_note n ON n.note_id = f.note_id "
               "WHERE n.superseded_by IS NULL AND " + c + " LIMIT ?")
        try:
            for r in con.execute(sql, list(a) + [POOL_LIMIT]):
                d = dict(r)
                pool.setdefault(d["note_id"] + "|" + d["text"][:60], d)
        except sqlite3.Error:
            pass
    rows = list(pool.values())
    # 打分：IDF 两遍 + 标题加成 + 冷记忆降权
    st = []
    for t, ic in terms:
        c, a, w = _term_cond(t, ic)
        if c:
            st.append((t.lower(), w, c, a))
    for r in rows:
        text, title, ms = (r["text"] or "").lower(), None, set()
        for i, (tl, w, c, a) in enumerate(st):
            if tl in text:
                ms.add(i)
            elif c.startswith("f.rowid IN"):
                sql = "SELECT 1 FROM memory_fts f WHERE f.note_id=? AND " + c
                if con.execute(sql, [r["note_id"]] + list(a)).fetchone():
                    ms.add(i)
        r["_ms"] = ms
    N = max(len(rows), 1)
    df = {}
    for r in rows:
        for i in r["_ms"]:
            df[i] = df.get(i, 0) + 1
    titles = {}
    for r in rows:
        if r["source_sid"] not in titles:
            t = con.execute("SELECT title FROM session WHERE sid=?", (r["source_sid"],)).fetchone()
            titles[r["source_sid"]] = (t["title"] if t and t["title"] else "").lower()
    now = None
    import time as _t
    now = _t.time()
    for r in rows:
        score = 0.0
        for i in r["_ms"]:
            tl, w, c, a = st[i]
            idf = math.log((N + 1) / (df.get(i, 0) + 1)) + 1.0
            score += w * idf
            if tl in titles.get(r["source_sid"], ""):
                score += 0.25 * w * idf
        score += 0.3 * len(r["_ms"])
        # Step 5 冷记忆降权：90 天内从未被命中过的记忆 ×0.45
        if r.get("last_hit"):
            try:
                age = now - _t.mktime(_t.strptime(r["last_hit"][:19], "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                age = 0
        else:
            age = None
        if not r.get("hits") and (age is None or age > COLD_DAYS * 86400):
            score *= COLD_PENALTY
        r["_cov"] = score
    rows.sort(key=lambda r: -r["_cov"])
    rows = rows[:n]
    if device or tool or typ or project:
        rows = [r for r in rows if (not device or r["device"] == device) and
                (not tool or r["tool"] == tool) and (not typ or r["type"] == typ) and
                (not project or project in (r["project"] or ""))]
    for r in rows:
        t = con.execute("SELECT title, source FROM session WHERE sid=?",
                        (r["source_sid"],)).fetchone()
        r["session_title"] = t["title"] if t else ""
        r["source"] = t["source"] if t else ""
    con.close()
    _record_hits(rows)
    return rows


def _record_hits(rows):
    """命中回写 hits/last_hit（Step 5 的另一半：被用到的记忆保鲜）。
    写完立刻 TRUNCATE checkpoint——本机 batonpass mcp 是常驻读连接，
    不 checkpoint 会让下一次 ro 打开卡在 WAL 恢复（单题 0.4s 双题挂死的老坑变体）。"""
    import time as _t
    try:
        con = sqlite3.connect(DB, timeout=5)
        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())
        for r in rows:
            con.execute("UPDATE memory_note SET hits=COALESCE(hits,0)+1, last_hit=? "
                        "WHERE note_id=?", (now, r["note_id"]))
        con.commit()
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        con.close()
    except sqlite3.Error:
        pass


def mark_superseded(old_note_id, new_note_id):
    """新旧结论冲突：旧记忆不删，标 superseded_by 指向新的（默认检索排除）。"""
    import time as _t
    con = sqlite3.connect(DB, timeout=15)
    now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())
    con.execute("UPDATE memory_note SET superseded_by=?, superseded_at=? WHERE note_id=?",
                (new_note_id, now, old_note_id))
    con.commit(); con.close()


def forget():
    """遗忘任务（接 sync-loop / cron 每日）：
    报告冷记忆数量供抽检，不删数据（markdown 正本不动，只降权+可人工 superseded）。"""
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    total, superseded = [con.execute(
        "SELECT count(*) FROM memory_note %s" % w).fetchone()[0]
        for w in ("", "WHERE superseded_by IS NOT NULL")]
    cold = con.execute(
        "SELECT count(*) FROM memory_note WHERE superseded_by IS NULL "
        "AND COALESCE(hits,0)=0 AND last_hit IS NULL AND at < date('now', '-%d day')"
        % COLD_DAYS).fetchone()[0]
    con.close()
    return {"total": total, "superseded": superseded, "cold": cold,
            "cold_rule": "90 天未命中且 hits=0 → 检索降权 ×%s（不删，人工可 superseded）" % COLD_PENALTY}


def random_notes(n=3):
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT f.text, n.* FROM memory_fts f JOIN memory_note n ON n.note_id=f.note_id "
        "ORDER BY RANDOM() LIMIT ?", (n,)).fetchall()]
    con.close()
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="*")
    ap.add_argument("-n", type=int, default=5)
    ap.add_argument("--expand", action="store_true")
    ap.add_argument("--device"); ap.add_argument("--tool")
    ap.add_argument("--type", dest="typ"); ap.add_argument("--project")
    ap.add_argument("--detail", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--random", type=int, metavar="N")
    ap.add_argument("--forget", action="store_true", help="遗忘任务（Step 5）")
    a = ap.parse_args()
    if a.forget:
        print(json.dumps(forget(), ensure_ascii=False, indent=1)); return
    if a.random:
        rows = random_notes(a.random)
    else:
        if not a.query:
            ap.error("要么给检索词，要么 --random N，要么 --forget")
        rows = search(" ".join(a.query), a.n, a.device, a.tool, a.typ, a.project, expand=a.expand)
    if a.json:
        print(json.dumps([{k: v for k, v in r.items() if not k.startswith("_")}
                          for r in rows], ensure_ascii=False, indent=1)); return
    if not rows:
        print("（0 命中）"); return
    print("%d 条命中：" % len(rows))
    for i, r in enumerate(rows, 1):
        print("%d. [%s] %s" % (i, r.get("type", "?"), (r.get("text") or "")[:80]))
        print("   %s · %s · %s · %s%s" % (
            r.get("device") or "?", r.get("tool") or "?",
            r.get("session_title") or r.get("source") or "?",
            (r.get("at") or "?")[:10],
            " · 冷" if not r.get("hits") and not r.get("last_hit") else ""))


if __name__ == "__main__":
    main()
