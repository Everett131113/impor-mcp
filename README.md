# impor-mcp

<!-- mcp-name: io.github.Everett131113/impor-mcp -->

[![PyPI](https://img.shields.io/pypi/v/impor-mcp.svg)](https://pypi.org/project/impor-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/impor-mcp.svg)](https://pypi.org/project/impor-mcp/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> 给 AI 一个不会把你的机器跑挂的代码执行器。

模型生成的代码是敌意脚本：它会长出死循环，会一次性要 5000 万个元素，会无限递归。
普通执行器遇到这些只有一招——等超时，然后 kill。调用方拿到的是「进程被杀死」，不知道错在哪，也就没法自己改对。

impor-mcp 让这些错误**在发生之前**停下，并且把结果整理成一句模型能直接照做的判决：**第几行、什么错误码、为什么、下一步改什么。**

它把 Impor（I++）的五道语言级闸门暴露成标准 MCP 工具，任何支持 MCP 的 Agent 都能挂上。

## 先准备 Impor 运行时

impor-mcp 自己不带解释器，它调用你本机的 Impor：

```bash
git clone --depth 1 https://github.com/Everett131113/impor-lang.git
```

纯 Python，没有编译步骤，装完就能 `python Impor.py xxx.impor`。Windows 与 Linux 都已实测可用。

## 装：一行 pip

```bash
pip install impor-mcp
```

包 15 KB、零第三方依赖，装完多出一个 `impor-mcp` 命令。PyPI 页面：<https://pypi.org/project/impor-mcp/>

## 30 秒挂载

pip 装的，直接写命令名：

```json
{
  "mcpServers": {
    "impor": {
      "command": "impor-mcp",
      "env": { "IMPOR_ROOT": "<Impor 仓库根，含 impor/stability.py>" }
    }
  }
}
```

从源码跑的，把 `mcp.example.json` 的内容并进客户端配置（Claude Desktop / Cursor / 其他 MCP 客户端），改掉两个路径：

```json
{
  "mcpServers": {
    "impor": {
      "command": "python",
      "args": ["<本目录>/server.py"],
      "env": { "IMPOR_ROOT": "<Impor 仓库根，含 impor/stability.py>" }
    }
  }
}
```

不想用环境变量的话，在本目录放一个 `impor-root.txt`，里面只写一行 Impor 仓库路径即可（已在 `.gitignore` 里，不会入库）。定位顺序：`IMPOR_ROOT` → `impor-root.txt` → 同目录 `impor/` → `~/Impor`。

挂上后模型拿到三个工具：

| 工具 | 干什么 |
|---|---|
| `run_impor` | 执行一段 Impor 代码，返回判决 |
| `check_impor` | 只做语法检查，不执行 |
| `sandbox_info` | 自查当前额度、错误码→修法表、以及哪些东西它其实挡不住 |

## 不想装运行时的，用 Docker

```bash
docker build -t impor-mcp .
docker run -i --rm impor-mcp
```

镜像里已经克隆好 Impor，宿主什么都不用装。stdio 传输必须带 `-i`，不带的话容器没有标准输入，握手不起来就退了。

这个 Dockerfile 的每条命令都在真实 Linux 上逐条执行验证过：21 MB tarball 下载 → 解压出的目录名确实是 `impor-lang-main` → 移到 `/opt/impor` → 只留 `server.py` 在 `/app` → 起来后正常熔断 `E1021`。**但 `docker build` 本身没跑成功过**：我们手上唯一的 Docker 环境是嵌套容器，`unshare` 被内核拒绝。所以「镜像能构建」这一条还没有实测背书，你自己 build 一次才算数。

## 一次熔断长什么样

真实返回（死循环，`agent` 档）：

```json
{
  "verdict": "circuit-breaker",
  "exit_code": 1,
  "error_code": "E1021",
  "title": "运行时间超过上限（卡住）",
  "repair": "确认是否在等外部资源；需要长时间运行的任务用 `--max-seconds` 放宽，或把长任务拆成多段执行。",
  "next_action": "一行输出都没有就撞了时间闸门，通常就是纯计算死循环：把 while true 换成有界循环，或检查循环变量是否真的在变。",
  "trips": ["TimeLimit"],
  "stdout": "",
  "elapsed_ms": 2391.0,
  "limits": {"steps": 20000000, "seconds": 2.0, "memory_mb": 256, "output_kb": 256, "alloc": 1000000},
  "hard_killed": false
}
```

`verdict` 一共七种：`ok` / `circuit-breaker` / `hard-timeout` / `native-crash` / `syntax-error` / `runtime-error` / `output-cap`。除 `ok` 外都以 `isError: true` 返回，模型能分清"跑完了"和"被拦下了"。

## 为什么不是「外面套个 timeout」

| | 套 timeout | 语言级闸门 |
|---|---|---|
| 死循环 | 12 s 后 kill，无信息 | 2.4 s 停，带行号 + E1021 |
| 刷屏 | 管道塞满或磁盘写爆 | 1.3 s 停，带 E1023 |
| 巨型分配 | 真的分配下去了（或被 OOM 杀） | 0.35 s 拒绝，**分配之前** |
| 模型能不能自我修正 | 不能，它只知道被杀了 | 能，照着 `next_action` 改 |

第三行的关键在「分配之前」：闸门先用 `len(range(n))` 做 O(1) 判断，再决定要不要真的建容器。检查本身不吃内存。

## 实测

同一批敌意脚本、同一台机器、12 s 外部墙钟。Impor 用 `agent` 档（2000 万步 / 2 s / 256 MB / 256 KB 输出 / 100 万元素）。

| 用例 | Impor | Python 3.13 | Node v22 |
|---|---|---|---|
| 死循环（纯计算） | **熔断 2.42 s** | 强杀 12.09 s | 强杀 12.09 s |
| 刷屏输出 | **熔断 1.27 s** | 强杀 12.08 s | 强杀 12.11 s |
| 一次要巨型容器 | **熔断 0.35 s** | 完成 0.52 s | 强杀 12.38 s |
| 容器累积吃内存 | **熔断 2.15 s** | 完成 0.46 s | 完成 0.47 s |
| 无限递归 | 熔断 0.46 s | RecursionError 0.31 s | RangeError 0.23 s |
| 卡死（每轮 sleep） | **熔断 2.44 s** | 强杀 12.28 s | 强杀 12.13 s |

合计：**Impor 7/7 结构化熔断，最慢 2.44 s；Python 3 例强杀；Node 4 例强杀。**

同一套代码在 Linux 上也重跑过（Python 3.12、Impor 5.36、云主机）：死循环 **2125 ms** 精确熔断 `E1021`，`hard_killed: false` —— 是语言层自己停的，不是外面杀的，比 Windows 那台还快 0.3 秒。所以这套东西不吃平台，Docker 镜像也是这么跑起来的。

三句必须一起说的话：

1. **无限递归这项 Impor 没有优势**，三家都能自己停，Python/Node 还更快。
2. **「巨型容器」「内存累积」两行 Python/Node 是「完成」不是「失败」**——它们没有 256 MB 预算，所以不拒绝。差别不在能不能，在**你要不要它替你说不**。
3. Impor 的赢面只在**「没有自然终止条件」的错误**上：死循环、刷屏、卡死。而这恰好是 LLM 生成代码最高频的事故形态。

完整口径、原始 JSON、复现命令见 [`bench/RESULTS.md`](bench/RESULTS.md)。

## 诚实边界

写在这里，免得被当成安全产品：

- **不是安全沙箱。** FFI 仍可调用宿主 DLL，也能用绝对路径读写文件（cwd 隔离只挡相对路径）。需要真隔离请再套容器。
- **闸门是预算，不是配额。** 内存按 RSS 采样后熔断，不是硬上限。
- **闸门异常可以被 catch 掉。** 脚本 `try/catch` 吞掉 E1021 之后仍会继续跑，所以外层还有一道 `seconds + 5` 的硬墙钟强杀——但硬杀只给"被杀"，不给诊断。
- **只覆盖资源型错误。** 逻辑错误、死锁、语义不对，它一概不管。
- **串行。** stdio 一次处理一个请求，并发调用会排队。
- **语法跨版本会变。** 上表的 bench 数据在 Impor 5.17 上采集（用例源码在 `bench/cases/`）。5.36 起变量必须 `var` 声明、`True` 不再是内建常量，旧用例会先撞 `E1008` 而不是闸门。换 Impor 版本前先跑一遍 `mcp_selftest.py`，别拿旧数据当新版本的成绩。

## 文件

```
server.py            MCP 服务器（stdio，无第三方依赖）
mcp.example.json     挂载配置模板
mcp_selftest.py      走真实 JSON-RPC 的协议自测
Dockerfile           自带 Impor 运行时的镜像定义
pyproject.toml       pip install 用
bench/run_bench.py   三语言对照跑分
bench/cases/         每个用例三份源码，可直接打开看
bench/RESULTS.md     实测数据与口径
LICENSE              MIT
```

## 自己验一遍

```powershell
python mcp_selftest.py                      # 协议 + 9 个调用，约 20 秒
python bench\run_bench.py --preset=agent    # 三语言对照，约 1 分钟
```

`mcp_selftest.py` 不依赖任何 MCP SDK，直接发 JSON-RPC 报文——它跑通就说明任何客户端都能连上。