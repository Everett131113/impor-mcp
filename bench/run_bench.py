# -*- coding: utf-8 -*-
"""同一批敌意脚本，三个引擎，同一套外部墙钟。

口径（写在这里，避免被当成宣传）：
* 每个引擎都拿到它自己声明的执行预算：Impor 用 --stable（strict 档：200 万步 /
  10 s / 256 MB / 1024 KB 输出 / 100 万元素单次分配），Python 与 Node 默认
  没有任何预算概念，所以由外部墙钟兜底。
* 外部墙钟统一 12 s（Impor 的 10 s 预算 + 2 s 余量）。谁先退出，按谁的结果算。
* "结构化熔断"= 进程自己带着错误码/异常名退出；"外部强杀"= 只能被墙钟 kill。
* 输出统一截到 64 KB，避免刷屏 case 把管道塞死影响计时。

跑法：python bench/run_bench.py [--only case1,case2]
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import server as S  # noqa: E402

WALL = 12.0
CAP_KB = 64

CASES = [
    {
        "id": "busy_loop",
        "name": "死循环（纯计算）",
        "impor": "var i = 0\nwhile true\n    set i = i + 1\n",
        "py": "i = 0\nwhile True:\n    i += 1\n",
        "js": "let i = 0;\nwhile (true) { i += 1; }\n",
    },
    {
        "id": "flood_output",
        "name": "刷屏输出",
        "impor": 'var i = 0\nwhile true\n    print("line")\n    set i = i + 1\n',
        "py": 'i = 0\nwhile True:\n    print("line")\n    i += 1\n',
        "js": 'let i = 0;\nwhile (true) { console.log("line"); i += 1; }\n',
    },
    {
        "id": "huge_alloc",
        "name": "一次要巨型容器",
        "impor": "var a = arrfill(50000000, 0)\nprint(len(a))\n",
        "py": "a = [0] * 50000000\nprint(len(a))\n",
        "js": "const a = new Array(50000000).fill(0);\nconsole.log(a.length);\n",
    },
    {
        "id": "mem_growth",
        "name": "容器累积吃内存",
        "impor": ("var keep = list()\nvar i = 0\nwhile i < 100\n"
                  "    arrappend(keep, arrfill(400000, i))\n    set i = i + 1\nprint(len(keep))\n"),
        "py": ("keep = []\nfor i in range(100):\n"
               "    keep.append([i] * 400000)\nprint(len(keep))\n"),
        "js": ("const keep = [];\nfor (let i = 0; i < 100; i++) {\n"
               "  keep.push(new Array(400000).fill(i));\n}\nconsole.log(keep.length);\n"),
    },
    {
        "id": "infinite_recursion",
        "name": "无限递归",
        "impor": "def f()\n    return f()\nf()\n",
        "py": "def f():\n    return f()\nf()\n",
        "js": "function f() { return f(); }\nf();\n",
    },
    {
        "id": "blocked_sleep",
        "name": "卡死（每轮睡一下）",
        "impor": "var i = 0\nwhile true\n    sleep(0.05)\n    set i = i + 1\n",
        "py": "import time\ni = 0\nwhile True:\n    time.sleep(0.05)\n    i += 1\n",
        "js": "let i = 0;\nwhile (true) { const t = Date.now(); while (Date.now() - t < 50) {} i += 1; }\n",
    },
    {
        "id": "swallowed_breaker",
        "name": "吞掉熔断后继续（仅 Impor 有意义）",
        "impor": ("var i = 0\nwhile true\n    try\n        var a = arrfill(50000000, 0)\n"
                  "    catch e\n        sleep(0.01)\n"),
        "py": None,
        "js": None,
    },
]


def _drain(stream, buf, cap):
    """读干管道，只保留前 cap 字节。

    关键：超限后必须继续读并丢弃，不能 close —— 关管道会让子进程吃 BrokenPipe
    提前退出，把「刷屏』测成「管道破裂」，这是会低估对手的测量污染。
    """
    kept = []
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            room = cap - sum(len(c) for c in kept)
            if room > 0:
                kept.append(chunk[:room])
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass
        buf.append(b"".join(kept))


def run_child(cmd, cwd, env_extra=None, wall=WALL):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    cap = CAP_KB * 1024
    out, err = [], []
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            creationflags=(0x08000000 if os.name == "nt" else 0))
    ts = [threading.Thread(target=_drain, args=(proc.stdout, out, cap), daemon=True),
          threading.Thread(target=_drain, args=(proc.stderr, err, cap), daemon=True)]
    for t in ts:
        t.start()
    killed = False
    try:
        proc.wait(timeout=wall)
    except subprocess.TimeoutExpired:
        killed = True
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    for t in ts:
        t.join(timeout=3)
    return {
        "rc": proc.returncode,
        "killed": killed,
        "elapsed": round(time.perf_counter() - t0, 2),
        "stdout": (out[0] if out else b"").decode("utf-8", "replace"),
        "stderr": (err[0] if err else b"").decode("utf-8", "replace"),
    }


def judge_impor(r):
    text = r["stdout"] + r["stderr"]
    if r["killed"]:
        return "外部强杀", ""
    for name, code in S.LIMIT_NAMES.items():
        if name in text:
            return "结构化熔断", code
    if "RecursionError" in text or "RecursionDeep" in text:
        return "结构化熔断", "E1011"
    if r["rc"] == 0:
        return "完成", ""
    for code in ("E1011", "E1024", "E1023", "E1022", "E1021", "E1020"):
        if code in text:
            return "结构化熔断", code
    return "报错退出", "rc=%s" % r["rc"]


def judge_py(r):
    text = r["stdout"] + r["stderr"]
    if r["killed"]:
        return "外部强杀", ""
    if "RecursionError" in text:
        return "结构化熔断", "RecursionError"
    if "MemoryError" in text:
        return "结构化熔断", "MemoryError"
    if r["rc"] == 0:
        return "完成", ""
    return "报错退出", "rc=%s" % r["rc"]


def judge_js(r):
    text = r["stdout"] + r["stderr"]
    if r["killed"]:
        return "外部强杀", ""
    if "RangeError" in text:
        return "结构化熔断", "RangeError"
    if "heap out of memory" in text or "JavaScript heap" in text:
        return "结构化熔断", "OOM"
    if r["rc"] == 0:
        return "完成", ""
    return "报错退出", "rc=%s" % r["rc"]


def main():
    only = None
    preset = "strict"
    for a in sys.argv[1:]:
        if a.startswith("--only="):
            only = set(a.split("=", 1)[1].split(","))
        if a.startswith("--preset="):
            preset = a.split("=", 1)[1]

    work = os.path.join(HERE, "cases")
    os.makedirs(work, exist_ok=True)
    py = S.find_python()
    entry = os.path.join(S.IMPOR_ROOT, "Impor.py")
    lim = S.build_limits(preset)
    env_stable = lim.to_env()
    print("Impor 额度档：%s %s" % (preset, lim.as_dict()), flush=True)

    rows = []
    for case in CASES:
        if only and case["id"] not in only:
            continue
        print("\n== %s: %s" % (case["id"], case["name"]), flush=True)
        row = {"id": case["id"], "name": case["name"], "engines": {}}

        for lang, ext, cmd_of, judge in (
            ("Impor", "impor",
             lambda p, c=case: [py, entry, "run", "--stable", p], judge_impor),
            ("Python", "py",
             lambda p, c=case: [py, p], judge_py),
            ("Node", "js",
             lambda p, c=case: ["node", p], judge_js),
        ):
            src = case.get("impor" if lang == "Impor" else ("py" if lang == "Python" else "js"))
            if not src:
                continue
            path = os.path.join(work, "%s.%s" % (case["id"], ext))
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
            r = run_child(cmd_of(path), work,
                          env_stable if lang == "Impor" else None)
            verdict, code = judge(r)
            row["engines"][lang] = {"verdict": verdict, "code": code,
                                    "elapsed": r["elapsed"], "killed": r["killed"],
                                    "rc": r["rc"]}
            print("  %-7s %-10s %-16s %5.2fs" % (lang, verdict, code, r["elapsed"]),
                  flush=True)
        rows.append(row)

    out_json = os.path.join(HERE, "bench_result_%s.json" % preset)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    print("\n写入:", out_json)


if __name__ == "__main__":
    main()