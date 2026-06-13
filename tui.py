#!/usr/bin/env python3
"""
Claude 抓包日志 TUI —— 可展开折叠地浏览一次请求的全生命周期。

三栏 master-detail:
    [日志文件列表]   [结构树(可展开折叠)]   [选中节点全文详情(滚动+换行)]

用法:
    .venv/bin/python tui.py            # 浏览 logs/
    .venv/bin/python tui.py <dir>      # 指定日志目录

键位:
    ↑/↓        移动        Enter/Space  展开/折叠树节点
    Tab        切换面板    j/k          详情区滚动
    r          刷新文件列表 q            退出
"""

import glob
import json
import os
import sys

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Footer, Header, ListItem, ListView, Static, Tree

LOG_DIR_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


# ───────────────────────── 数据渲染(纯文本,真换行) ─────────────────────────

def _pretty(obj) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2)
    except Exception:
        return str(obj)


def render_content(content) -> str:
    """message.content 可能是 str 或 block 列表 → 可读纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _pretty(content)
    parts = []
    for b in content:
        if not isinstance(b, dict):
            parts.append(str(b))
            continue
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "thinking":
            parts.append("[thinking]\n" + b.get("thinking", ""))
        elif t == "tool_use":
            parts.append(f"[tool_use] {b.get('name')}\n" + _pretty(b.get("input", {})))
        elif t == "tool_result":
            err = " (is_error)" if b.get("is_error") else ""
            parts.append(f"[tool_result {b.get('tool_use_id','')}{err}]\n"
                         + render_content(b.get("content", "")))
        elif t == "image":
            parts.append("[image]")
        else:
            parts.append(f"[{t}]\n" + _pretty(b))
    return "\n\n".join(parts)


def _snippet(s, n=46) -> str:
    s = " ".join((s or "").split())
    return s[:n] + ("…" if len(s) > n else "")


def build_tree(tree: Tree, d: dict) -> None:
    """把一个日志 dict 铺成树;每个节点的 .data 是它的全文详情。"""
    tree.clear()
    rb = d.get("request", {}).get("body", {})
    resp = d.get("response", {})
    rc = resp.get("reconstructed", {}) or {}

    root = tree.root
    root.label = f"#{d.get('id')}  {d.get('method')} {d.get('path')}"
    root.data = (f"{d.get('method')} {d.get('path')}\nts={d.get('ts')}\n"
                 f"status={resp.get('status')}")
    root.expand()

    # ── request ──
    req = root.add("▸ request", expand=True)
    if isinstance(rb, dict):
        meta = [f"model       = {rb.get('model') or rc.get('model')}",
                f"status      = {resp.get('status')}",
                f"stop_reason = {rc.get('stop_reason')}"]
        if rb.get("output_config"):
            meta.append(f"effort      = {rb['output_config'].get('effort')}")
        if rb.get("thinking"):
            meta.append(f"thinking    = {rb['thinking'].get('type')}")
        if rb.get("max_tokens"):
            meta.append(f"max_tokens  = {rb.get('max_tokens')}")
        if rc.get("usage"):
            meta.append("usage       = " + _pretty(rc["usage"]))
        req.add_leaf("meta", data="\n".join(meta))

        # system
        sysblk = rb.get("system")
        if sysblk:
            if isinstance(sysblk, list):
                snode = req.add(f"▸ system ({len(sysblk)} blocks)")
                for i, blk in enumerate(sysblk):
                    txt = blk.get("text", "") if isinstance(blk, dict) else str(blk)
                    snode.add_leaf(f"[{i}] {_snippet(txt)}", data=txt)
            else:
                req.add_leaf("system", data=str(sysblk))

        # tools
        tools = rb.get("tools") or []
        if tools:
            tnode = req.add(f"▸ tools ({len(tools)})")
            for t in tools:
                if not isinstance(t, dict):
                    continue
                detail = (f"{t.get('name')}\n\n{t.get('description','')}\n\n"
                          f"input_schema:\n{_pretty(t.get('input_schema', {}))}")
                tnode.add_leaf(t.get("name", "?"), data=detail)

        # messages
        msgs = rb.get("messages") or []
        if msgs:
            mnode = req.add(f"▸ messages ({len(msgs)})")
            for i, m in enumerate(msgs):
                body = render_content(m.get("content", ""))
                mnode.add_leaf(f"[{i}] {m.get('role')} — {_snippet(body)}", data=body)
    else:
        req.add_leaf("body", data=_pretty(rb))

    # ── response ──
    rs = root.add("▸ response", expand=True)
    if rc.get("text"):
        rs.add_leaf(f"assistant text — {_snippet(rc['text'])}", data=rc["text"])
    for tu in rc.get("tool_use", []):
        rs.add_leaf(f"tool_use: {tu.get('name')}",
                    data=f"{tu.get('name')}  ({tu.get('id')})\n\n" + _pretty(tu.get("input", {})))
    for stu in rc.get("server_tool_use", []):
        rs.add_leaf(f"server_tool_use: {stu.get('name')}",
                    data=f"{stu.get('name')}  ({stu.get('id')})")
    if not rc and resp.get("body"):
        rs.add_leaf("body", data=_pretty(resp.get("body")))
    if resp.get("sse_raw"):
        rs.add_leaf("sse_raw (原始流)", data=resp["sse_raw"])


# ───────────────────────────────── App ─────────────────────────────────

class LogTUI(App):
    CSS = """
    #files  { width: 34; border: round $accent; }
    #tree   { width: 52; border: round $accent; }
    #detail-scroll { border: round $accent; }
    #detail { padding: 0 1; }
    ListView > ListItem { padding: 0 1; }
    """
    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("r", "refresh", "刷新"),
        Binding("j", "scroll_detail_down", "详情↓", show=False),
        Binding("k", "scroll_detail_up", "详情↑", show=False),
    ]

    def __init__(self, log_dir: str):
        super().__init__()
        self.log_dir = log_dir
        self.paths: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield ListView(id="files")
            yield Tree("(选一个日志)", id="tree")
            with VerticalScroll(id="detail-scroll"):
                yield Static("← 选一个节点查看详情", id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "Claude 抓包日志"
        self.action_refresh()

    # ── 文件列表 ──
    def action_refresh(self) -> None:
        self.paths = sorted(glob.glob(os.path.join(self.log_dir, "*.json")))
        lv = self.query_one("#files", ListView)
        lv.clear()
        if not self.paths:
            lv.append(ListItem(Static("logs/ 为空")))
            self.sub_title = self.log_dir
            return
        for p in self.paths:
            lv.append(ListItem(Static(os.path.basename(p))))
        self.sub_title = f"{len(self.paths)} 条 · {self.log_dir}"
        lv.index = len(self.paths) - 1  # 默认选最新
        lv.focus()

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        idx = event.list_view.index
        if idx is None or idx >= len(self.paths):
            return
        try:
            d = json.load(open(self.paths[idx], encoding="utf-8"))
        except Exception as e:
            self.query_one("#detail", Static).update(f"读取失败:{e!r}")
            return
        build_tree(self.query_one("#tree", Tree), d)

    # ── 树节点 → 详情 ──
    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data
        self.query_one("#detail", Static).update(data if data else event.node.label)

    def action_scroll_detail_down(self) -> None:
        self.query_one("#detail-scroll", VerticalScroll).scroll_down()

    def action_scroll_detail_up(self) -> None:
        self.query_one("#detail-scroll", VerticalScroll).scroll_up()


def main() -> None:
    log_dir = sys.argv[1] if len(sys.argv) > 1 else LOG_DIR_DEFAULT
    LogTUI(log_dir).run()


if __name__ == "__main__":
    main()
