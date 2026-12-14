# -*- coding: utf-8 -*-
"""impor-mcp —— 把 Impor 的五道资源闸门暴露成 MCP 工具。

为什么不是一层薄包装：

1. 语言层闸门（impor.stability）给出 E1020–E1024、行号、以及官方口径的「为什么 / 修法」，
   这些映射直接复用 impor.diagnostics.code_info，不在这里重写文案。
2. 进程层再加一道硬墙钟 kill。原因是 Impor 的闸门以异常形式抛出，脚本自己 try/catch
   就能把它吞掉然后继续跑 —— 语言层挡不住「吞掉熔断继续死循环」。外层 kill 才是硬边界。
3. cwd 隔离到本次请求的临时目录：不可信脚本的相对路径读写不会落到仓库或用户目录。

传输：stdio，每行一个 JSON-RPC 2.0 消息（MCP 的 stdio 约定）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SERVER_NAME = "impor-mcp"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2025-06-18"

# ---------------------------------------------------------------- Impor 定位


def _candidate_roots():
    """按优先级找 Impor 仓库根：环境变量 → 同目录 impor-root.txt → 相对路径 → ~/Impor。"""
    here = os.path.dirname(os.path.abspath(__file__))
    yield os.environ.get("IMPOR_ROOT") or ""
    try:
        with open(os.path.join(here, "impor-root.txt"), "r", encoding="utf-8") as f:
            yield f.read().strip()
    except OSError:
        pass
    yield os.path.join(here, "impor")
    yield os.path.join(here, "..", "impor")
    yield os.path.expanduser("~/Impor")
    yield os.path.expanduser("~/impor-lang")


def find_impor_root():
    for c in _candidate_roots():
        if not c:
            continue
        c = os.path.abspath(c)
        if os.path.isfile(os.path.join(c, "impor", "stability.py")):
            return c
    return None


IMPOR_ROOT = find_impor_root()

Limits = classify = code_info = None
KIND_LIMIT = KIND_TIMEOUT = KIND_CRASH = KIND_OUTPUT = KIND_OK = None
LIMIT_NAMES = {}

if IMPOR_ROOT:
    sys.path.insert(0, IMPOR_ROOT)
    try:
        from impor.stability import (Limits, classify, KIND_LIMIT, KIND_TIMEOUT,
                                     KIND_CRASH, KIND_OUTPUT, KIND_OK, LIMIT_NAMES)
        from impor.diagnostics import code_info
    except Exception as e:  # pragma: no cover - 环境损坏时的降级
        sys.stderr.write("impor-mcp: 无法加载 impor 包：%s\n" % e)
        Limits = None


# ---------------------------------------------------------------- 限额预设

PRESETS = {
    # agent 档是为「工具调用」定的，不是批改档。
    # 实测：--stable 走纯解释器约 4.8 ms / 千步，所以 200 万步要 9.6 秒才熔断；
    # 工具调用等不起。这里把 steps 设得很宽，靠 seconds 当主力闸门，2 秒必停。
    "agent": {"steps": 20000000, "seconds": 2.0, "memory_mb": 256,
              "output_kb": 256, "alloc": 1000000},
    # 下面两档与 impor.stability 保持一致，供需要更长预算的调用方显式选择。
    "strict": {"steps": 2000000, "seconds": 10.0, "memory_mb": 256,
               "output_kb": 1024, "alloc": 1000000},
    "default": {"steps": 5000000, "seconds": 30.0, "memory_mb": 768,
                "output_kb": 8192, "alloc": 8000000},
}


def build_limits(preset="agent", overrides=None):
    if Limits is None:
        raise RuntimeError("impor 包未加载")
    base = Limits(**PRESETS.get(preset, PRESETS["agent"]))
    if overrides:
        kw = {}
        for k in ("steps", "seconds", "memory_mb", "output_kb", "alloc"):
            if k in overrides and overrides[k] is not None:
                kw[k] = overrides[k]
        if kw:
            base = Limits(base=base.as_dict(), **kw)
    return base


# ---------------------------------------------------------------- 子进程围栏

def _drain(stream, buf, cap, flag):
    total = 0
    chunks = []
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                room = max(0, cap - (total - len(chunk)))
                if room:
                    chunks.append(chunk[:room])
                flag["hit"] = True
                break
            chunks.append(chunk)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass
        buf.append(b"".join(chunks))


def find_python():
    """挑解释器：IMPOR_PYTHON > 当前解释器 > PATH 里的 python。"""
    for c in (os.environ.get("IMPOR_PYTHON"), sys.executable):
        if c and os.path.isfile(c):
            return c
    return "python"


def run_fenced(args, limits, hard_timeout, capture_kb=1024, workdir=None):
    """在子进程里跑 `python <IMPOR_ROOT>/Impor.py <args>`，父进程永远活着。

    为什么不用 `-m impor`：嵌入式 Python（venv / 精简发行版）会忽略 PYTHONPATH，
    从而 "No module named impor"。改成脚本入口后，sys.path[0] 自动是 Impor.py
    所在目录，跟 README 里的官方用法完全一致。

    返回 dict：rc / stdout / stderr / elapsed / timed_out / output_capped
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = IMPOR_ROOT + (os.pathsep + env["PYTHONPATH"]
                                      if env.get("PYTHONPATH") else "")
    env.update(limits.to_env())

    entry = os.path.join(IMPOR_ROOT, "Impor.py")
    cmd = [find_python(), entry] + [str(a) for a in args]
    cap = max(64, int(capture_kb)) * 1024
    out_buf, err_buf = [], []
    out_flag, err_flag = {"hit": False}, {"hit": False}

    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=workdir or IMPOR_ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL,
                            creationflags=(0x08000000 if os.name == "nt" else 0))
    threads = [
        threading.Thread(target=_drain, args=(proc.stdout, out_buf, cap, out_flag), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err_buf, cap, err_flag), daemon=True),
    ]
    for t in threads:
        t.start()

    timed_out = False
    try:
        proc.wait(timeout=hard_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    for t in threads:
        t.join(timeout=3)

    return {
        "rc": proc.returncode,
        "stdout": (out_buf[0] if out_buf else b"").decode("utf-8", "replace"),
        "stderr": (err_buf[0] if err_buf else b"").decode("utf-8", "replace"),
        "elapsed": round(time.perf_counter() - t0, 3),
        "timed_out": timed_out,
        "output_capped": out_flag["hit"] or err_flag["hit"],
    }


# ---------------------------------------------------------------- 结果整形

VERDICT_OF_KIND = {
    "ok": "ok",
    "script-error": "runtime-error",
    "syntax": "syntax-error",
    "circuit-breaker": "circuit-breaker",
    "crash": "native-crash",
    "timeout": "hard-timeout",
    "output-cap": "output-cap",
}

FALLBACK_REPAIR = {
    "circuit-breaker": "触发了语言层资源闸门：缩小输入规模，或给循环加上真正的出口条件。",
    "hard-timeout": "外层墙钟强杀：脚本可能吞掉了熔断异常后继续运行，或阻塞在 IO / sleep / FFI 上。",
    "native-crash": "子进程异常终止（可能是 FFI 或递归导致的原生崩溃）：把该段逻辑拆小后重试。",
    "output-cap": "输出超过采集上限：关掉调试打印，只输出汇总。",
    "syntax-error": "语法在编译期被拒绝：按 stderr 的行号改写，Impor 不会静默忽略不支持的写法。",
    "runtime-error": "运行期异常：按 error_code 查修法后重试。",
    "ok": "",
}


def _first_limit_code(text):
    for name, code in LIMIT_NAMES.items():
        if name in text or code in text:
            return code
    return None


def _extract_error_code(text):
    import re
    m = re.search(r"\bE(\d{4})\b", text or "")
    return "E" + m.group(1) if m else None


def _next_action(verdict, code, stdout):
    """给模型一句「下一步做什么」，比错误标题更有行动性。

    语言层的文案是给人读的（为什么 / 修法 / 文档锚点），这里补的是给模型读的：
    同一个 E1021，纯计算死循环和等 IO 的处置完全不同，靠 stdout 有没有内容区分。
    """
    if verdict == "ok":
        return ""
    if code == "E1020":
        return "循环条件不会收敛。给 while 加真正的出口条件，或把迭代上界调小后重试。"
    if code == "E1021":
        if not (stdout or "").strip():
            return ("一行输出都没有就撞了时间闸门，通常就是纯计算死循环："
                    "把 while true 换成有界循环，或检查循环变量是否真的在变。")
        return "已经有部分输出才撞闸门：把任务拆成多段跑，或显式放宽 seconds。"
    if code == "E1022":
        return "内存累积超限。别把中间结果一直 append 到同一个全局容器里，改成分批处理并释放。"
    if code == "E1023":
        return "输出刷屏。删掉循环里的调试 print，只打印汇总。"
    if code == "E1024":
        return "单次分配过大。分批建容器（例如每批 10 万元素），或确认这个规模是否必要。"
    if code == "E1011":
        return "递归没有基线条件。先写 if 的终止分支，再写递归调用。"
    if verdict == "hard-timeout":
        return "外层墙钟强杀：语言层闸门没有拦住（可能被 try/catch 吞掉，或卡在单条阻塞语句上）。缩短阻塞、去掉吞异常的 catch 后重试。"
    if verdict == "native-crash":
        return "子进程异常终止。把这段拆小后重试；涉及 FFI 时先确认 DLL 架构与签名。"
    if verdict == "syntax-error":
        return "语法在编译期被拒绝。按 stderr 的行号改写；Impor 用缩进成块，没有分号和括号。"
    return "按 error_code 查修法后重试。"


def shape_run_result(raw, limits, preset):
    """把子进程结果变成一份机器可读的判决。"""
    tail = (raw["stderr"] or "") + (raw["stdout"] or "")
    kind = classify(raw["rc"], raw["timed_out"], raw["output_capped"], tail)
    verdict = VERDICT_OF_KIND.get(kind, "runtime-error")

    code = _first_limit_code(tail) or _extract_error_code(tail)
    title = repair = ""
    if code and code_info is not None:
        info = code_info(code)
        if info:
            title = info.get("title") or ""
            repair = info.get("fix") or ""
    if not repair:
        repair = FALLBACK_REPAIR.get(verdict, "")

    trips = [n for n in LIMIT_NAMES if n in tail]

    return {
        "verdict": verdict,
        "exit_code": raw["rc"],
        "error_code": code or "",
        "title": title,
        "repair": repair,
        "next_action": _next_action(verdict, code, raw["stdout"]),
        "trips": trips,
        "stdout": raw["stdout"],
        "stderr": raw["stderr"],
        "elapsed_ms": round(raw["elapsed"] * 1000, 1),
        "limits": limits.as_dict(),
        "preset": preset,
        "output_truncated": raw["output_capped"],
        "hard_killed": raw["timed_out"],
    }


# ---------------------------------------------------------------- 工具执行

def tool_run_impor(arguments):
    code = arguments.get("code") or ""
    if not isinstance(code, str) or not code.strip():
        return {"error": "code 不能为空"}
    preset = arguments.get("preset") or "agent"
    if preset not in PRESETS:
        preset = "agent"
    limits = build_limits(preset, arguments.get("limits"))

    # 语言层先给 seconds 秒触发 E1021；外层再留 5 秒兜住「吞掉熔断继续跑」。
    hard_timeout = float(limits.seconds) + 5.0

    workdir = tempfile.mkdtemp(prefix="impor-mcp-")
    path = os.path.join(workdir, "snippet.impor")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        raw = run_fenced(["run", "--stable", path], limits, hard_timeout,
                         capture_kb=min(limits.output_kb, 1024) * 2,
                         workdir=workdir)
        return shape_run_result(raw, limits, preset)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def tool_check_impor(arguments):
    code = arguments.get("code") or ""
    if not isinstance(code, str) or not code.strip():
        return {"error": "code 不能为空"}

    workdir = tempfile.mkdtemp(prefix="impor-mcp-")
    path = os.path.join(workdir, "snippet.impor")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        limits = build_limits("strict")
        raw = run_fenced(["check", path], limits, 30.0, capture_kb=256,
                         workdir=workdir)
        ok = raw["rc"] == 0
        out = (raw["stdout"] or "") + (raw["stderr"] or "")
        return {
            "verdict": "ok" if ok else "syntax-error",
            "exit_code": raw["rc"],
            "error_code": "" if ok else (_extract_error_code(out) or ""),
            "stdout": raw["stdout"],
            "stderr": raw["stderr"],
            "elapsed_ms": round(raw["elapsed"] * 1000, 1),
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def tool_sandbox_info(_arguments):
    codes = []
    if code_info is not None:
        for c in ("E1020", "E1021", "E1022", "E1023", "E1024",
                  "E1011", "E1012", "E1001", "E1003", "E1008"):
            info = code_info(c)
            if info:
                codes.append({"code": info["code"], "title": info["title"],
                              "repair": info.get("fix") or ""})
    return {
        "impor_root": IMPOR_ROOT or "",
        "impor_loaded": Limits is not None,
        "presets": PRESETS,
        "error_codes": codes,
        "notes": [
            "闸门在语言层：给出 E1020–E1024、行号与修法，脚本可 catch。",
            "闸门可被 try/catch 吞掉，所以外层还有 seconds+5 的硬墙钟强杀。",
            "每次请求在独立临时工作目录里执行，相对路径读写不会落回仓库。",
            "闸门不等同于安全沙箱：FFI 仍可调用宿主 DLL，需要强隔离时请再套容器。",
        ],
    }


TOOLS = [
    {
        "name": "run_impor",
        "description": (
            "Execute Impor (I++) source code inside a resource-governed fence. "
            "Every run happens in a child process guarded by five language-level "
            "circuit breakers (steps, wall clock, RSS, output bytes, single allocation) "
            "plus an outer hard kill. Failures return a structured verdict with a "
            "machine-readable error code and a repair hint, so you can fix the code "
            "and retry instead of parsing a stack trace."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Impor 源码。缩进成块，无分号无括号。"},
                "preset": {"type": "string", "enum": ["agent", "strict", "default"],
                           "description": "额度预设。agent=工具调用档（2 秒 / 256MB / 256KB 输出，默认）；strict=批改档（200万步/10s）；default=宽松档（500万步/30s）。"},
                "limits": {
                    "type": "object",
                    "description": "覆盖单项额度，未给的沿用 preset。",
                    "properties": {
                        "steps": {"type": "integer"},
                        "seconds": {"type": "number"},
                        "memory_mb": {"type": "integer"},
                        "output_kb": {"type": "integer"},
                        "alloc": {"type": "integer"},
                    },
                },
            },
            "required": ["code"],
        },
    },
    {
        "name": "check_impor",
        "description": (
            "Parse and statically check Impor source without executing it. "
            "Returns syntax diagnostics with line numbers and stable error codes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Impor 源码。"}},
            "required": ["code"],
        },
    },
    {
        "name": "sandbox_info",
        "description": (
            "Describe the current sandbox: limit presets, the error-code -> repair "
            "mapping, and the honest boundary of what these guards do not cover."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]

HANDLERS = {
    "run_impor": tool_run_impor,
    "check_impor": tool_check_impor,
    "sandbox_info": tool_sandbox_info,
}


# ---------------------------------------------------------------- MCP 传输

def _write(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(msg_id, result):
    _write({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _error(msg_id, code, message):
    _write({"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}})


def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # 通知（无 id）不返回任何东西
    if msg_id is None and method:
        return

    if method == "initialize":
        _result(msg_id, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "执行 Impor 代码。run_impor 的返回是判决（verdict），不是裸 stdout："
                "verdict=ok 才算成功；circuit-breaker / hard-timeout 表示被闸门拦下，"
                "按 repair 字段改写代码再试。"
            ),
        })
        return

    if method == "tools/list":
        _result(msg_id, {"tools": TOOLS})
        return

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if not fn:
            _error(msg_id, -32602, "未知工具：%s" % name)
            return
        try:
            payload = fn(args)
        except Exception as e:
            payload = {"verdict": "server-error", "error": "%s: %s" % (type(e).__name__, e)}
        is_err = payload.get("verdict") not in (None, "ok")
        if "error" in payload and "verdict" not in payload:
            is_err = True
        _result(msg_id, {
            "content": [{"type": "text",
                         "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "isError": bool(is_err),
        })
        return

    if method in ("ping", "logging/setLevel"):
        _result(msg_id, {})
        return

    if msg_id is not None:
        _error(msg_id, -32601, "未实现的方法：%s" % method)


def main():
    if not IMPOR_ROOT:
        sys.stderr.write(
            "impor-mcp: 找不到 Impor 仓库，请设置 IMPOR_ROOT 指向含 impor/stability.py 的目录\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            handle(msg)
        except Exception as e:
            if isinstance(msg, dict) and msg.get("id") is not None:
                _error(msg.get("id"), -32603, "%s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        print(json.dumps({"impor_root": IMPOR_ROOT, "loaded": Limits is not None},
                         ensure_ascii=False))
        sys.exit(0)
    main()