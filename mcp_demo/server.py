#!/usr/bin/env python3
"""
最小 MCP Server —— 零依赖，只用 Python 标准库。
MCP 底层就是「按行分隔的 JSON-RPC 2.0 消息，走 stdin/stdout」，
这个文件把协议完整地摊开，方便你理解每一次交互。

运行方式（由 MCP 客户端拉起，不是自己手动跑）:
    python3 server.py
客户端（Host）会把 JSON-RPC 请求写进我们的 stdin，
我们把响应写到 stdout —— 就这么简单。
"""
import json
import sys
from datetime import datetime

SERVER_INFO = {"name": "demo-server", "version": "1.0.0"}

# ---------- 1. 定义工具（这是 MCP 的核心价值所在） ----------
# 告诉客户端："我有哪些函数可以给 AI 调用"
TOOLS = [
    {
        "name": "get_time",
        "description": "获取当前时间",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "add",
        "description": "两个整数相加",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "integer", "description": "第一个数"},
                "b": {"type": "integer", "description": "第二个数"},
            },
            "required": ["a", "b"],
        },
    },
]

# ---------- 2. 工具的具体实现 ----------
def call_tool(name, args):
    if name == "get_time":
        return {"time": datetime.now().isoformat()}
    if name == "add":
        return {"result": args["a"] + args["b"]}
    raise ValueError(f"未知工具: {name}")

# ---------- 3. 处理每一条 JSON-RPC 消息 ----------
def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")

    # 通知(notification)没有 id，不需要回复
    if method == "notifications/initialized":
        return None

    if method == "initialize":
        # 握手：客户端问"你是谁、支持什么能力"
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "tools/list":
        # 客户端问"你有哪些工具"
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        # 客户端说"帮我调用某个工具"（AI 决定调哪个、传什么参数）
        name = msg["params"]["name"]
        args = msg["params"].get("arguments", {})
        try:
            out = call_tool(name, args)
            content = [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"content": content}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}

    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"未知方法: {method}"}}

# ---------- 4. 主循环：逐行读 stdin，逐行写 stdout ----------
if __name__ == "__main__":
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        resp = handle(json.loads(line))
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)
