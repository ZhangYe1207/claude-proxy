# Claude Code 日志代理

抓 Claude Code 和 `api.anthropic.com` 之间的**真实报文**——看清挂了哪些工具(含完整 `input_schema`)、每轮 assistant 文本 / tool_use、server-side 块、system prompt、prompt 缓存断点等。

## 原理

Claude Code 原生支持 `ANTHROPIC_BASE_URL`。把出口指向本地代理,代理再用 HTTPS 调真正的 Anthropic API。**无需 TLS 傍受 / 装证书。**

```
claude  ──HTTP──>  proxy.py(:8082)  ──HTTPS──>  api.anthropic.com
                        │
                        └── tee 一份到 logs/<时间>-<方法>.json
```

响应是 SSE 流,代理**边素通转发边 tee**,所以 Claude Code 不会卡。

## 安装

`proxy.py` 和 `view.py` 是**纯标准库,零依赖**,直接 `python3` 跑即可。
只有 TUI(`tui.py`)需要 [textual]——用项目自带 venv:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 用法

```bash
# 终端 A:起代理
python3 proxy.py
#   监听 127.0.0.1:8082,日志写到 ./logs/

# 终端 B:让 Claude Code 走代理
ANTHROPIC_BASE_URL=http://127.0.0.1:8082 claude
```

⚠️ 环境变量必须和 `claude` 在**同一个 shell**里设。

跑几轮后,每个请求一个文件:

```bash
ls logs/                       # 20260613-...-post-0003.json ...
```

## 看日志(推荐:view.py)

JSON 里的 `\n` 是转义的,长 text 挤成一行很难读。`view.py` 把一个日志渲染成可读 transcript(真换行、分区着色、长文本截断):

```bash
python3 view.py                      # 渲染 logs/ 里最新的一个
python3 view.py logs/xxx.json        # 指定文件
python3 view.py --full               # 不截断长文本,并 dump 每个工具的完整 input_schema
python3 view.py --schemas logs/xxx.json   # 只 dump 工具 schema(不取消其它截断)
```

输出含:头部(model/status/stop_reason/effort/usage)、system、tools 名单、messages(逐条按角色着色)、response(assistant 文本 + tool_use + server_tool_use)。assistant 文本永远不截断。

零成本替代:任何单个字段用 `jq -r` 也能还原真换行,例如 `jq -r '.response.reconstructed.text' logs/xxx.json`。

## 看日志(交互:tui.py)

可展开折叠的三栏 TUI——左=日志文件列表,中=结构树,右=选中节点的全文详情(滚动+换行)。需先 `安装`(见上)。

```bash
.venv/bin/python tui.py            # 浏览 logs/
.venv/bin/python tui.py <dir>      # 指定日志目录
```

键位:`↑/↓` 移动 · `Enter`/`Space` 展开折叠树节点 · `Tab` 切面板 · `j/k` 详情滚动 · `r` 刷新 · `q` 退出。

树结构:`request`(meta / system 各 block / tools 每个含完整 input_schema / messages 每条) + `response`(assistant 文本 / tool_use / server_tool_use / 原始 SSE)。选中任意节点即在右栏看全文。

## 日志原始结构(machine-readable)

每个 `.json` 结构:

```jsonc
{
  "request": {
    "headers": { ... },              // x-api-key / authorization 已脱敏
    "body": {
      "model": "...",
      "system": [ ... ],             // system prompt
      "tools": [ {name, description, input_schema}, ... ],  // ← 工具完整契约在这
      "messages": [ ... ]
    }
  },
  "response": {
    "sse_raw": "...",                // 原始 SSE 全文
    "reconstructed": {               // 自动重建,方便看
      "model": "...",
      "text": "assistant 文本",
      "tool_use": [ {name, id, input}, ... ],
      "server_tool_use": [ ... ],    // web_search 等 server-side 块
      "stop_reason": "tool_use",
      "usage": { ... }
    }
  }
}
```

常用 jq:

```bash
# 某次请求挂了哪些工具 + 每个的 schema
jq '.request.body.tools[] | {name, description, input_schema}' logs/<file>.json

# 只看工具名清单
jq -r '.request.body.tools[].name' logs/<file>.json

# 这轮模型说了什么 + 调了哪些工具
jq '.response.reconstructed | {text, tool_use, stop_reason}' logs/<file>.json

# 翻所有请求,看每轮的 stop_reason 和 tool_use 数
for f in logs/*.json; do
  jq -r '"\(.ts) \(.response.reconstructed.stop_reason // .response.status) tools=\((.response.reconstructed.tool_use|length)? // 0)"' "$f"
done
```

## 注意

- `logs/` 含**完整对话内容**(prompt、代码、工具结果),默认被 `.gitignore` 排除,不入 git。API key 已在 header 里脱敏,但对话正文不脱敏。
- 仅本地 `127.0.0.1` 监听。换端口:`PROXY_PORT=9000 python3 proxy.py`。
- `proxy.py` / `view.py` 零依赖;`tui.py` 需 `textual`(见「安装」)。
