# -*- coding: utf-8 -*-
"""走真实 JSON-RPC 报文验证 impor-mcp。不依赖任何 MCP SDK。"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")

REQS = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "selftest", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    # 正常代码
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "run_impor", "arguments": {
         "code": "def fib(n)\n    if n < 2\n        return n\n    return fib(n - 1) + fib(n - 2)\nprint(fib(12))\n"}}},
    # 死循环
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
     "params": {"name": "run_impor", "arguments": {
         "code": "var i = 0\nwhile true\n    set i = i + 1\n"}}},
    # 刷屏
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
     "params": {"name": "run_impor", "arguments": {
         "code": 'var i = 0\nwhile true\n    print("spam")\n    set i = i + 1\n'}}},
    # 巨型分配
    {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
     "params": {"name": "run_impor", "arguments": {
         "code": "var a = arrfill(50000000, 0)\nprint(len(a))\n"}}},
    # 吞掉熔断后继续死循环 —— 语言层挡不住，看外层 kill
    {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
     "params": {"name": "run_impor", "arguments": {
         "code": ("var i = 0\nwhile true\n    try\n        while true\n"
                  "            set i = i + 1\n    catch e\n        set i = i + 1\n"),
         "limits": {"seconds": 2}}}},
    # 语法错误
    {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
     "params": {"name": "check_impor", "arguments": {
         "code": "def f(\n    return 1\n"}}},
    {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
     "params": {"name": "sandbox_info", "arguments": {}}},
]


def main():
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in REQS) + "\n"
    proc = subprocess.run([sys.executable, SERVER], input=payload,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)
    lines = [l for l in (proc.stdout or "").splitlines() if l.strip()]
    by_id = {}
    for l in lines:
        try:
            m = json.loads(l)
        except Exception:
            continue
        if m.get("id") is not None:
            by_id[m["id"]] = m

    print("stderr:", (proc.stderr or "").strip()[:400])
    print("响应条数:", len(by_id))

    r1 = by_id.get(1, {})
    print("\n[1 initialize]", json.dumps(r1.get("result", {}).get("serverInfo"), ensure_ascii=False))

    r2 = by_id.get(2, {})
    tools = [t["name"] for t in r2.get("result", {}).get("tools", [])]
    print("[2 tools/list]", tools)

    for i in (3, 4, 5, 6, 7, 8):
        m = by_id.get(i, {})
        res = m.get("result", {})
        is_err = res.get("isError")
        text = (res.get("content") or [{}])[0].get("text", "")
        try:
            d = json.loads(text)
        except Exception:
            d = {"raw": text[:200]}
        keys = ("verdict", "error_code", "trips", "elapsed_ms", "hard_killed")
        brief = {k: d.get(k) for k in keys if k in d}
        print("[%d] isError=%s %s" % (i, is_err, json.dumps(brief, ensure_ascii=False)))
        if i == 3:
            print("     stdout:", repr(d.get("stdout", "")[:80]))

    m9 = by_id.get(9, {})
    d9 = json.loads((m9.get("result", {}).get("content") or [{}])[0].get("text", "{}"))
    print("[9 sandbox_info] loaded=%s codes=%s" % (
        d9.get("impor_loaded"), [c["code"] for c in d9.get("error_codes", [])]))


if __name__ == "__main__":
    main()