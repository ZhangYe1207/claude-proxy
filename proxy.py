#!/usr/bin/env python3
"""
Claude Code 日志代理 —— 抓 /v1/messages 的真实请求/响应报文。

用法:
    python3 proxy.py            # 监听 127.0.0.1:8082
    # 另开一个 shell:
    ANTHROPIC_BASE_URL=http://127.0.0.1:8082 claude

原理:Claude Code 原生支持 ANTHROPIC_BASE_URL,把出口指到本地代理,
代理再用 HTTPS 调真正的 api.anthropic.com。无需 TLS 傍受 / 装证书。

特点:
- 流式素通(SSE 实时转发,不缓冲 → Claude Code 不会卡)
- 每个请求落一个 logs/<时间>-<方法>.json,含:
    · request:  headers(已脱敏 x-api-key/authorization) + body(JSON 美化)
    · response: 原始 SSE 全文 + 重建出的 assistant 文本 / tool_use / stop_reason / usage
- 纯标准库,零 pip 依赖
"""

import http.client
import http.server
import json
import os
import socketserver
import ssl
import sys
import threading
import time
from datetime import datetime

UPSTREAM_HOST = "api.anthropic.com"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("PROXY_PORT", "8082"))
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
UPSTREAM_TIMEOUT = 900  # 秒,给长 agentic turn 留足时间

# 转发时不该原样传给上游的请求头(逐跳头 + 我们要改写的)
DROP_REQ_HEADERS = {"host", "content-length", "connection", "accept-encoding"}
# 回传给客户端时不该原样传的响应头(让本代理自己控制连接/编码)
DROP_RESP_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}
REDACT = {"x-api-key", "authorization"}

os.makedirs(LOG_DIR, exist_ok=True)
_counter_lock = threading.Lock()
_counter = 0


def _next_id() -> int:
    global _counter
    with _counter_lock:
        _counter += 1
        return _counter


def _redact_headers(headers) -> dict:
    out = {}
    for k, v in headers.items():
        out[k] = "***REDACTED***" if k.lower() in REDACT else v
    return out


def reconstruct_sse(raw: str) -> dict:
    """把 SSE 文本尽力还原成一个可读的消息摘要。纯锦上添花,绝不抛异常。"""
    summary = {"model": None, "text": "", "tool_use": [], "stop_reason": None,
               "usage": None, "server_tool_use": [], "events": []}
    try:
        cur_tool = None
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                ev = json.loads(payload)
            except Exception:
                continue
            t = ev.get("type")
            summary["events"].append(t)
            if t == "message_start":
                msg = ev.get("message", {})
                summary["model"] = msg.get("model")
                summary["usage"] = msg.get("usage")
            elif t == "content_block_start":
                blk = ev.get("content_block", {})
                bt = blk.get("type")
                if bt == "tool_use":
                    cur_tool = {"name": blk.get("name"), "id": blk.get("id"), "input": ""}
                    summary["tool_use"].append(cur_tool)
                elif bt == "server_tool_use":
                    summary["server_tool_use"].append(
                        {"name": blk.get("name"), "id": blk.get("id")})
            elif t == "content_block_delta":
                d = ev.get("delta", {})
                dt = d.get("type")
                if dt == "text_delta":
                    summary["text"] += d.get("text", "")
                elif dt == "input_json_delta" and cur_tool is not None:
                    cur_tool["input"] += d.get("partial_json", "")
            elif t == "content_block_stop":
                cur_tool = None
            elif t == "message_delta":
                d = ev.get("delta", {})
                if d.get("stop_reason"):
                    summary["stop_reason"] = d.get("stop_reason")
                if ev.get("usage"):
                    summary["usage"] = {**(summary["usage"] or {}), **ev["usage"]}
        # tool_use 的 input 收集完后尝试解析成对象
        for tu in summary["tool_use"]:
            try:
                tu["input"] = json.loads(tu["input"]) if tu["input"] else {}
            except Exception:
                pass
    except Exception as e:
        summary["_reconstruct_error"] = repr(e)
    return summary


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音默认访问日志
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        rid = _next_id()
        started = time.time()
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")

        # ---- 读取请求体 ----
        length = int(self.headers.get("Content-Length", 0) or 0)
        req_body = self.rfile.read(length) if length else b""

        fwd_headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in DROP_REQ_HEADERS}
        fwd_headers["Host"] = UPSTREAM_HOST

        record = {
            "id": rid,
            "ts": ts,
            "method": self.command,
            "path": self.path,
            "request": {
                "headers": _redact_headers(self.headers),
                "body": _try_json(req_body),
            },
            "response": {},
        }

        # ---- 调上游 ----
        try:
            conn = http.client.HTTPSConnection(
                UPSTREAM_HOST, timeout=UPSTREAM_TIMEOUT,
                context=ssl.create_default_context())
            conn.request(self.command, self.path, body=req_body, headers=fwd_headers)
            resp = conn.getresponse()
        except Exception as e:
            self.send_error(502, f"upstream error: {e}")
            record["response"] = {"error": repr(e)}
            _write_log(ts, self.command, rid, record)
            print(f"[{ts}] #{rid} {self.command} {self.path} → 502 upstream error: {e}")
            return

        # ---- 回传响应头(改写连接/编码控制) ----
        self.send_response_only(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() in DROP_RESP_HEADERS:
                continue
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        # ---- 流式素通 + tee ----
        chunks = []
        try:
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                chunks.append(chunk)
        except Exception as e:
            record["response"]["stream_error"] = repr(e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

        raw = b"".join(chunks).decode("utf-8", "replace")
        ctype = resp.getheader("Content-Type", "")
        record["response"].update({
            "status": resp.status,
            "headers": dict(resp.getheaders()),
            "content_type": ctype,
        })
        if "text/event-stream" in ctype:
            record["response"]["sse_raw"] = raw
            record["response"]["reconstructed"] = reconstruct_sse(raw)
        else:
            record["response"]["body"] = _try_json(raw.encode())

        _write_log(ts, self.command, rid, record)

        # ---- 控制台一行摘要 ----
        dur = time.time() - started
        rc = record["response"].get("reconstructed") or {}
        extra = ""
        if rc:
            n_tu = len(rc.get("tool_use") or [])
            n_stu = len(rc.get("server_tool_use") or [])
            extra = f" stop={rc.get('stop_reason')} tool_use={n_tu}"
            if n_stu:
                extra += f" server_tool_use={n_stu}"
        print(f"[{ts}] #{rid} {self.command} {self.path} → {resp.status} "
              f"({dur:.1f}s){extra} → {_logname(ts, self.command, rid)}")


def _try_json(body: bytes):
    if not body:
        return ""
    try:
        return json.loads(body)
    except Exception:
        return body.decode("utf-8", "replace")


def _logname(ts, method, rid) -> str:
    return f"{ts}-{method.lower()}-{rid:04d}.json"


def _write_log(ts, method, rid, record):
    path = os.path.join(LOG_DIR, _logname(ts, method, rid))
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"!! 写日志失败 {path}: {e}", file=sys.stderr)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)  # 重定向到文件时也实时刷新
    except Exception:
        pass
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(f"Claude 日志代理已启动 → http://{LISTEN_HOST}:{LISTEN_PORT}")
    print(f"日志目录:{LOG_DIR}")
    print(f"在另一个 shell 里跑:\n"
          f"    ANTHROPIC_BASE_URL=http://{LISTEN_HOST}:{LISTEN_PORT} claude\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
