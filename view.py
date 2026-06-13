#!/usr/bin/env python3
"""
把一个抓包日志渲染成可读 transcript(真实换行,不再是一行 \\n)。

用法:
    python3 view.py                       # 渲染 logs/ 里最新的一个
    python3 view.py logs/xxx.json         # 渲染指定文件
    python3 view.py --full                # 不截断长文本(system/tool_result 等)
    python3 view.py --schemas logs/xxx.json   # 额外 dump 工具完整 input_schema
"""

import glob
import json
import os
import sys

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
TRUNC = 2000  # 每段文本默认截断长度(--full 关闭)


def c(code, s):  # 终端着色,非 TTY 时退化为纯文本
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else s


def hr(title):
    print("\n" + c("1;36", f"── {title} " + "─" * max(0, 40 - len(title))))


def trunc(s, full):
    s = s or ""
    if full or len(s) <= TRUNC:
        return s
    return s[:TRUNC] + c("2", f"\n… [+{len(s) - TRUNC} 字符,用 --full 看全]")


def render_content(content, full, indent="  "):
    """content 可能是 str 或 block 列表;返回可读字符串。"""
    if isinstance(content, str):
        return _ind(trunc(content, full), indent)
    if not isinstance(content, list):
        return _ind(json.dumps(content, ensure_ascii=False), indent)
    out = []
    for b in content:
        if not isinstance(b, dict):
            out.append(_ind(str(b), indent))
            continue
        t = b.get("type")
        if t == "text":
            out.append(_ind(trunc(b.get("text", ""), full), indent))
        elif t == "thinking":
            out.append(_ind(c("2", "[thinking] ") + trunc(b.get("thinking", ""), full), indent))
        elif t == "tool_use":
            out.append(_ind(c("33", f"[tool_use] {b.get('name')}"), indent))
            out.append(_ind(_pretty(b.get("input", {}), full), indent + "  "))
        elif t == "tool_result":
            tid = b.get("tool_use_id", "")
            err = " (is_error)" if b.get("is_error") else ""
            out.append(_ind(c("35", f"[tool_result {tid}{err}]"), indent))
            out.append(render_content(b.get("content", ""), full, indent + "  "))
        elif t == "image":
            out.append(_ind(c("2", "[image]"), indent))
        else:
            out.append(_ind(c("2", f"[{t}] ") + trunc(json.dumps(b, ensure_ascii=False), full), indent))
    return "\n".join(out)


def _ind(s, indent):
    return "\n".join(indent + line for line in (s or "").split("\n"))


def _pretty(obj, full):
    try:
        s = json.dumps(obj, ensure_ascii=False, indent=2)
    except Exception:
        s = str(obj)
    return trunc(s, full)


def main():
    args = sys.argv[1:]
    full = "--full" in args
    schemas = "--schemas" in args
    paths = [a for a in args if not a.startswith("--")]

    if paths:
        path = paths[0]
    else:
        files = sorted(glob.glob(os.path.join(LOG_DIR, "*.json")))
        if not files:
            print(f"logs/ 里没有日志文件({LOG_DIR})", file=sys.stderr)
            sys.exit(1)
        path = files[-1]

    d = json.load(open(path, encoding="utf-8"))
    rb = d.get("request", {}).get("body", {})
    resp = d.get("response", {})
    rc = resp.get("reconstructed", {}) or {}

    # ── 头部 ──
    print(c("1", f"━━━ #{d.get('id')}  {d.get('method')} {d.get('path')}  {d.get('ts')} ━━━"))
    meta = [f"model={rb.get('model') or rc.get('model')}",
            f"status={resp.get('status')}",
            f"stop_reason={rc.get('stop_reason')}"]
    if isinstance(rb, dict):
        if rb.get("output_config"):
            meta.append(f"effort={rb['output_config'].get('effort')}")
        if rb.get("thinking"):
            meta.append(f"thinking={rb['thinking'].get('type')}")
    print(c("2", "  " + "  ".join(str(m) for m in meta)))
    if rc.get("usage"):
        print(c("2", "  usage=" + json.dumps(rc["usage"], ensure_ascii=False)))

    if not isinstance(rb, dict):
        # 非 messages 请求(如 GET /v1/models),直接 dump
        hr("response")
        print(render_content(resp.get("body", resp.get("sse_raw", "")), full))
        return

    # ── system ──
    sysblk = rb.get("system")
    if sysblk:
        hr("system")
        if isinstance(sysblk, list):
            print(render_content(sysblk, full, indent=""))
        else:
            print(trunc(sysblk, full))

    # ── tools ──
    tools = rb.get("tools") or []
    if tools:
        hr(f"tools ({len(tools)})")
        names = [t.get("name") for t in tools if isinstance(t, dict)]
        print("  " + ", ".join(str(n) for n in names))
        if schemas or full:
            for t in tools:
                if not isinstance(t, dict):
                    continue
                print(c("33", f"\n  • {t.get('name')}") + c("2", f" — {t.get('description','')[:80]}"))
                print(_ind(_pretty(t.get("input_schema", {}), full), "    "))

    # ── messages ──
    msgs = rb.get("messages") or []
    if msgs:
        hr(f"messages ({len(msgs)})")
        for i, m in enumerate(msgs):
            role = m.get("role")
            color = {"user": "32", "assistant": "34", "system": "36"}.get(role, "0")
            print(c(color, f"\n  [{i}] {role}"))
            print(render_content(m.get("content", ""), full, indent="    "))

    # ── response ──
    hr("response")
    if rc.get("text"):
        print(c("34", "[assistant text]"))
        print(_ind(rc["text"], "  "))  # 响应文本永远不截断
    for tu in rc.get("tool_use", []):
        print(c("33", f"\n[tool_use] {tu.get('name')}") + c("2", f"  ({tu.get('id')})"))
        print(_ind(_pretty(tu.get("input", {}), full), "  "))
    for stu in rc.get("server_tool_use", []):
        print(c("35", f"\n[server_tool_use] {stu.get('name')}") + c("2", f"  ({stu.get('id')})"))
    if not rc and resp.get("sse_raw"):
        print(c("2", "(无法重建,原始 SSE:)"))
        print(trunc(resp["sse_raw"], full))


if __name__ == "__main__":
    main()
