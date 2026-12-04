#!/usr/bin/env python3
"""黄金集 Recall@N 评测器 —— 对你自己的 golden-set 跑检索评测。

本脚本不内置任何题目：哪几个问题值得问、答案应该落在哪些会话上，只有你
自己说了算。黄金集放 ~/.batonpass/memory/golden-set.json，格式：

[
  {"q": "PowerShell 脚本在中文 Windows 上有哪些坑",
   "expect_sids": ["期望命中的会话 sid（top-N 命中任一即记 hit）"],
   "expect_keywords": ["或：期望 top-N 条目正文里出现的词，如 wscript"]},
  ...
]

判定规则：给了 expect_sids 用 sid 判定；否则用 expect_keywords 判定。
用法：
  bp-eval.py            # 默认 top 5
  bp-eval.py --top 10
门槛 0.80。先建自己的黄金集，再信任何记忆系统——包括这一个。
"""
import importlib.util
import json
import os
import sys

_spec = importlib.util.spec_from_file_location(
    "bp_mem_search",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bp-mem-search.py"))
_m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_m)   # 文件名带连字符，不能直接 import
search = _m.search

GOLDEN = os.path.expanduser("~/.batonpass/memory/golden-set.json")


def load_golden():
    try:
        with open(GOLDEN, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        sys.exit("找不到 %s —— 先自己写黄金集（格式见本文件头部注释）。" % GOLDEN)
    except ValueError as e:
        sys.exit("黄金集 JSON 解析失败：%s" % e)


def main():
    qs = [q for q in load_golden() if isinstance(q, dict) and q.get("q")]
    if not qs:
        sys.exit("黄金集是空的。")
    top = int(sys.argv[sys.argv.index("--top") + 1]) if "--top" in sys.argv else 5
    hits = 0
    print("=" * 72)
    print("黄金集 · Recall@%d 评测（%d 题）" % (top, len(qs)))
    print("=" * 72)
    for item in qs:
        q = str(item["q"])
        expect_sids = {str(s) for s in (item.get("expect_sids") or [])}
        kws = [str(k).lower() for k in (item.get("expect_keywords") or [])]
        rows = search(q, n=top, expand=True)
        got = {r.get("source_sid") for r in rows}
        if expect_sids:
            ok = bool(got & expect_sids)
            why = "sid 命中" if ok else "top%d 无期望 sid（got %s）" % (
                top, ",".join(s[:8] for s in list(got)[:3]) or "空")
        elif kws:
            ok = any(any(k in (r.get("text") or "").lower() for k in kws)
                     for r in rows)
            why = "关键词命中" if ok else "top%d 无期望关键词" % top
        else:
            ok = False
            why = "题目既没给 expect_sids 也没给 expect_keywords"
        hits += ok
        print("%s %s" % ("✅" if ok else "❌", q))
        print("     %s · %d 条返回" % (why, len(rows)))
    print("-" * 72)
    r = hits / len(qs)
    print("Recall@%d = %d/%d = %.2f   %s（门槛 0.80）" % (
        top, hits, len(qs), r, "达标" if r >= 0.8 else "未达标 — 检索需迭代"))
    return 0 if r >= 0.8 else 1


if __name__ == "__main__":
    sys.exit(main())
