#!/usr/bin/env python3
"""batonpass 记忆问答链 —— 检索 → LLM 生成式回答（带引用溯源）。

用法：
    bp-mem-ask.py "<问题>" [-n 6] [--no-expand] [--raw]

链路：bp-mem-search（jieba+IDF+LLM扩展检索 top-N）→ 拼上下文（带出处元数据）
→ 本地网关 LLM 生成回答（只准依据记忆条目，引用 [n]，没有就说没有）→ 输出回答+溯源。
"""
import sqlite3, os, json, argparse, re, subprocess, tempfile

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, ".batonpass", "library.db")

# bp-mem-search.py 文件名带连字符，importlib 加载
import importlib.util
_d = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("bp_mem_search", os.path.join(_d, "bp-mem-search.py"))
_m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_m)
search = _m.search

MODEL = os.environ.get("BP_LLM_MODEL", "deepseek-chat")   # 任何 OpenAI 兼容模型名
GATEWAY = (os.environ.get("BP_LLM_BASE", "http://127.0.0.1:3425/v1").rstrip("/")
           + "/chat/completions")

ASK_PROMPT = """你是记忆问答助手。只根据下面的记忆条目回答用户问题，规则：
1. 只用条目里的信息，不许编造、不许用你自己的知识补充事实。
2. 引用格式：结论后跟 [编号]，如「原因是 X[2]」。
3. 条目里没有答案就明确说「记忆里没有这条」，可以列出最接近的条目。
4. 先给结论（一两句），再给依据（可多条），最后列出引用编号对应的出处。
5. 条目之间结论冲突时，优先采用日期更新的条目，并指出冲突。

记忆条目：
{context}

用户问题：{question}
"""


def _llm(prompt, timeout=120):
    try:
        api_key = open(os.environ.get("BP_LLM_KEY")
                       or os.path.join(HOME, ".batonpass", "llm.key")).read().strip()
    except OSError:
        return None
    body = json.dumps({"model": MODEL,
                       "messages": [{"role": "user", "content": prompt}],
                       "temperature": 0.2}).encode()
    fd, tmp = tempfile.mkstemp(suffix=".json"); os.write(fd, body); os.close(fd)
    try:
        r = subprocess.run(["curl", "-s", "-m", str(timeout), GATEWAY,
                            "-H", "Content-Type: application/json",
                            "-H", "Authorization: Bearer " + api_key,
                            "--data-binary", "@" + tmp], capture_output=True, timeout=timeout + 5)
        try:
            return json.loads(r.stdout)["choices"][0]["message"]["content"].strip()
        except Exception:
            return None
    except Exception:
        return None
    finally:
        os.remove(tmp)


def build_context(rows):
    """检索结果 → 带出处元数据的上下文块。"""
    lines = []
    for i, r in enumerate(rows, 1):
        meta = "来源：会话《%s》 · %s · %s · %s" % (
            (r.get("session_title") or "?")[:40], r.get("tool") or "?",
            (r.get("at") or "?")[:10], r.get("device") or "?")
        lines.append("[%d] (%s) %s\n    %s" % (i, r.get("type", "?"), r.get("text") or "", meta))
    return "\n".join(lines)


def ask(q, n=6, expand=True):
    rows = search(q, n=n, expand=expand)
    if not rows:
        return {"answer": "（检索零命中——记忆库里有这个词相关的内容吗？换个问法试试）",
                "sources": [], "rows": []}
    ctx = build_context(rows)
    ans = _llm(ASK_PROMPT.format(context=ctx, question=q))
    if ans is None:
        ans = "（LLM 网关没答上来；以下是原始检索结果，直接看条目）\n" + ctx
    # 引用合法性检查：[n] 必须在 1..len(rows)
    refs = sorted(set(int(x) for x in re.findall(r"\[(\d+)\]", ans)
                      if x.isdigit() and 1 <= int(x) <= len(rows)))
    bad_refs = [x for x in set(re.findall(r"\[(\d+)\]", ans))
                if not x.isdigit() or not (1 <= int(x) <= len(rows))]
    return {"answer": ans, "sources": [rows[i-1] for i in refs],
            "rows": rows, "bad_refs": bad_refs}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("question", nargs="+")
    ap.add_argument("-n", type=int, default=6, help="检索条数（进上下文的条目数）")
    ap.add_argument("--no-expand", action="store_true", help="跳过 LLM 查询扩展（快 5s）")
    ap.add_argument("--raw", action="store_true", help="只输出回答正文（给脚本用）")
    a = ap.parse_args()
    q = " ".join(a.question)
    out = ask(q, n=a.n, expand=not a.no_expand)
    if a.raw:
        print(out["answer"])
        return
    print(out["answer"])
    if out.get("bad_refs"):
        print("\n⚠️  模型引用了不存在的编号：%s" % out["bad_refs"])
    if out["sources"]:
        print("\n—— 溯源 ——")
        for i, s in enumerate(out["sources"], 1):
            print("[%d] %s · %s · %s · %s" % (
                i, (s.get("text") or "")[:56], s.get("tool") or "?",
                (s.get("session_title") or "?")[:28], (s.get("at") or "?")[:10]))


if __name__ == "__main__":
    main()
