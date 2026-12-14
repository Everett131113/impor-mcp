## impor-mcp v0.1.0

给 AI Agent 一个不会把你的机器跑挂的代码执行器。

把 Impor 的 `--stable` 五道语言级闸门包装成 MCP 工具。LLM 生成的代码在**语言层**被熔断，而不是靠外层 `kill` 进程。

### 安装

需要先有 Impor 运行时（[impor-lang](https://github.com/Everett131113/impor-lang)，纯 Python，无编译步骤），然后：

```bash
pip install https://github.com/Everett131113/impor-mcp/releases/download/v0.1.0/impor_mcp-0.1.0-py3-none-any.whl
```

也可以用本 release 附件里的 wheel 离线安装。

`IMPOR_ROOT` 指向 Impor 仓库根目录，或把路径写进 server 同目录的 `impor-root.txt`。

### 三个工具

| 工具 | 用途 |
|---|---|
| `run_impor` | 执行 Impor 代码，返回判决（verdict）而非裸 stdout |
| `check_impor` | 只做语法检查，不执行 |
| `sandbox_info` | 读取当前生效的预算表和运行时信息 |

返回的 `verdict` 有七种：`ok` / `circuit-breaker` / `hard-timeout` / `native-crash` / `syntax-error` / `runtime-error` / `output-cap`。非 `ok` 时会附带 `repair` 字段，直接告诉模型该改什么。

### 实测（agent 档：2.0s 语言层时间闸门 + 12s 外部墙钟）

| 用例 | Impor | Python 3.13 | Node v22 |
|---|---|---|---|
| 死循环 | 熔断 E1021 2.42s | 强杀 12.09s | 强杀 12.09s |
| 刷屏 | 熔断 E1023 1.27s | 强杀 12.08s | 强杀 12.11s |
| 巨型分配 | 熔断 E1024 0.35s | 完成 0.52s | 强杀 12.38s |
| 内存累积 | 熔断 E1022 2.15s | 完成 0.46s | 完成 0.47s |
| 无限递归 | E1011 0.46s | RecursionError 0.31s | RangeError 0.23s |
| 卡死 sleep | 熔断 E1021 2.44s | 强杀 12.28s | 强杀 12.13s |

Impor 7/7 结构化熔断，最慢 2.44 秒。

### 三条边界，别当宣传看

1. **无限递归这项 Impor 没有优势。** 三家都能自己停，Python 和 Node 还更快。
2. **巨型分配、内存累积两行 Python/Node 是「完成」不是「失败」。** 它们没有 256MB 预算，所以不拒绝。差别不在能不能停，在你是否要它替你说不。
3. **Impor 的赢面只在「没有自然终止条件的错误」上**——死循环、刷屏、卡死。而这恰好是 LLM 生成代码最高频的事故形态。

### 架构决定

`impor serve` 的 DLL 快路径**没有闸门**，闸门只挂在解释器路径上。所以本 MCP 层走子进程围栏（`run_isolated`），不走 serve。这一点在源码里确认过。

`strict` 档（200 万步）在纯解释器下约 4.8ms/千步，死循环要 9.6 秒才熔断，工具调用等不起。因此定义了 `agent` 档：步数几乎不管，靠 2 秒墙钟当主力闸门。

### 复现

```bash
python bench/run_bench.py --preset=agent
```