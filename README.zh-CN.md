<div align="center">

<img src="docs/assets/hero-banner.svg" alt="minecraft-harness — 主世界、下界与末地体素场景及四智能体协作轨迹" width="100%" />

# minecraft-harness

**基于 Mojang Vanilla Minecraft 1.20.4 的独立加固多智能体编程实验框架，完整复现 [`arXiv:2610.22319v1`](https://arxiv.org/abs/2610.22319) 公开方法论。**

<p>
  <a href="https://arxiv.org/abs/2610.22319"><img src="https://img.shields.io/badge/arXiv-2610.22319v1-b31b1b?style=flat-square&logo=arxiv&logoColor=white" alt="arXiv:2610.22319v1" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.0-red?style=flat-square" alt="License: MITNC-1.0" /></a>
  <a href="https://github.com/I0G4N/minecraft-harness/stargazers"><img src="https://img.shields.io/github/stars/I0G4N/minecraft-harness?style=flat-square&color=f59e0b" alt="GitHub Stars" /></a>
  <a href="https://github.com/I0G4N/minecraft-harness/commits/main"><img src="https://img.shields.io/github/last-commit/I0G4N/minecraft-harness?style=flat-square&color=6366f1" alt="Last Commit" /></a>
  <img src="https://img.shields.io/badge/Minecraft-1.20.4%20Vanilla-2ea043?style=flat-square" alt="Minecraft 1.20.4 Vanilla" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Node.js-22%2B-339933?style=flat-square&logo=nodedotjs&logoColor=white" alt="Node.js 22+" />
  <img src="https://img.shields.io/badge/Containers-Podman%20%26%20Docker-892ca0?style=flat-square" alt="Podman & Docker" />
  <img src="https://img.shields.io/badge/Runtimes-Codex%20%C2%B7%20DSH%20%C2%B7%20Pi%20%C2%B7%20Python-4f46e5?style=flat-square" alt="Runtimes: Codex, DSH, Pi, Python" />
  <img src="https://img.shields.io/badge/Replay-.mcpr%20opt--in-7c3aed?style=flat-square" alt="Replay .mcpr opt-in" />
</p>

<p>
  <a href="#news">最新动态</a> ·
  <a href="#why-minecraft-harness">亮点对比</a> ·
  <a href="#architecture">系统架构</a> ·
  <a href="#security">安全边界</a> ·
  <a href="#interface">交互示例</a> ·
  <a href="#runtimes">多运行时</a> ·
  <a href="#benchmarks">实验基准</a> ·
  <a href="#quick-start">快速开始</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#docs">文档索引</a>
</p>

<p>
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

</div>

---

4 名对等编程智能体与 1 名独立 **Observer** 编程智能体共同运行于 **Minecraft Java 版 1.20.4** 生存/简单原版世界：零预置技能库、零作弊指令、内核级多容器隔离、不可篡改的服务端证据判分、9 视图本地实验观测台、单文件离线 HTML 归档与可选 `.mcpr` 无损数据包录像。

<a id="news"></a>
## 🔥 最新动态

- **`[2026-12]`** **目录规范化与双语首页焕新：** 分层整理 `docs/`、`configs/`、`scripts/` 并统一 `bot_runtime/test/`；新增双主题 SVG 架构/安全/基准图与中英双语首页。
- **`[2026-12]`** **单文件离线观测台导出：** 新增 [`scripts/tools/export_offline_dashboard.py`](scripts/tools/export_offline_dashboard.py)，可将完整核验聊天记录、记忆文件、程序源码与预渲染 3D 世界视图打包为独立 HTML 文件。
- **`[2026-12]`** **可选 ServerReplay (`.mcpr`) 与 `s24` 通关实录：** `mc-paper-codex-replay-s24`（`Codex + gpt-6.2-sol`，随机种子）在 **`4h 46m 31s`** 内解锁 `[Free the End]`，`0` 次服务端重启，生成 **`22/22`** 份有效 `.mcpr` 录像（`929 MB`）。
- **`[2026-12]`** **加固 DSH `0.4.0-rc.1` 桥接：** 新增 `dsh_runner.py` / `dsh_observer_runner.py`（PTC 与标准模式，锁定 Node 24），保留原生 Harness 身份并支持回合内压缩记忆快照注入。
- **`[2026-12]`** **原生 Codex CLI 运行时：** 新增 `codex app-server` 接入，支持 OAuth 刷新与 `openai_responses` 后端（如 `gpt-6.2-sol`、DeepSeek `v4.1-flash`）。

---

<a id="why-minecraft-harness"></a>
## ✨ 核心亮点与方案对比

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🧱 忠实还原 Vanilla 1.20.4</h3>
      <p>使用经 SHA-1 校验的官方 Mojang <code>server.jar</code>（无 Spigot/Paper、无 <code>spigot.yml</code>），默认真随机 64 位种子、<code>view-distance=10</code>、生存/简单难度禁用作弊，且默认保持 <code>mineflayer-pathfinder@2.4.5</code> 原版未修改（<code>PATCH_PATHFINDER=0</code>）。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔐 纵深防御与多容器隔离</h3>
      <p>控制面与只读、<code>--network none</code> 智能体容器严格分离：<code>AF_UNIX + SO_PEERCRED</code> 认证 IPC、stdin 一次性密钥信封、<code>prctl_guard.c</code>、gVisor/Podman JS 沙箱（<code>sandbox.so</code> seccomp）以及按玩家绑定的 <code>identityN</code> 代理。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🔌 可插拔多智能体运行时</h3>
      <p>同一套实验协议可无缝切换 <strong>Codex CLI</strong>（<code>app-server</code>）、<strong>DSH 0.4.0-rc.1</strong>（PTC 与标准模式）、<strong>Pi</strong>（RPC + <code>prctl_guard</code>）或内置 <strong>Python</strong> 兜底循环，支持 <code>1–16</code> 名玩家扩展与 Rootless Podman 3.4.4+ / Slurm / Docker 部署。</p>
    </td>
    <td width="50%" valign="top">
      <h3>📊 权威判分、观测台与回放</h3>
      <p><code>[Free the End]</code> 通关必须同时具备服务端日志与 SHA-256 世界快照佐证。内置回环 9 视图观测台（含多维度 3D 存档地图）、单文件离线 HTML 归档导出器，以及可选被动录制的原生 <code>.mcpr</code> 回放服务端。</p>
    </td>
  </tr>
</table>

### 与常见 Minecraft 智能体框架对比

| 维度 | `minecraft-harness`（`arXiv:2610.22319v1`） | 技能库型单智能体框架（如 Voyager 类） | 对话/动作型 Bot 框架（如 Mindcraft 类） |
| --- | --- | --- | --- |
| **预置技能库** | 无（`mineflayer-pathfinder@2.4.5` 原版未改） | 持久化可复用 JS 技能库 | 通常内置高层动作/指令封装 |
| **作弊与停表** | 禁用（`op=0`，持续实时生存） | 通常回合制停表 / 可选辅助指令 | 多为可配置，偏向交互体验 |
| **多智能体与审计** | 4 名对等玩家 + 独立 §2.1 Observer（只读团队记忆） | 多为单智能体课程循环 | 支持多 Bot 协作，通常无独立审计者 |
| **OS / seccomp 沙箱** | 只读容器 + `sandbox.so` + `identityN` 代理 | 本地 Node 进程 / 基础 VM | 多为宿主受信任进程 |
| **通关核验** | 原版服务端日志 `[Free the End]` + SHA-256 快照 | 依赖 Bot 状态 / 进度观测 | 多为自报或临时判定 |
| **回放与可观测性** | 9 视图观测台、离线 HTML、可选 `.mcpr` | 轨迹日志与技能目录 | 控制台日志 / 实时聊天 |

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="architecture"></a>
## 🏛️ 系统架构

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img alt="minecraft-harness 三层系统架构图" src="docs/assets/architecture-light.svg" width="100%" />
  </picture>
</div>

- **第一层 — 可信控制面（宿主机 / 守护 Supervisor）：** 持有上游 API 密钥、单写入 SQLite 账本（`events.sqlite3`）、原子团队预算（`model.max_retries: 0`）、世界检查点、权威证据采集器及本地回环观测台。
- **第二层 — 隔离智能体容器（`runner_mode: container`）：** 每位玩家（`1..16`，论文对齐默认 `4`）与独立 Observer 均运行在只读、`--cap-drop=ALL`、`--network none` 容器内，仅通过 `AF_UNIX + SO_PEERCRED` 套接字与宿主模型转发器通信。
- **第三层 — 沙箱执行与原版世界：** 生成的 JS 程序经玩家作用域 Unix Broker 进入 `bot_runtime`（Node 22+）与隔离 Worker 沙箱（`gVisor runsc` / Podman + `sandbox.so`），经固定 `identity1..N` 代理接入 Mojang Vanilla **1.20.4**（或可选 Fabric + ServerReplay `.mcpr`）。

协议细节见 [`docs/architecture/ARCHITECTURE_MULTIPROCESS.md`](docs/architecture/ARCHITECTURE_MULTIPROCESS.md) 与 [`docs/architecture/RUNNER_ARCH_CONTRACT.md`](docs/architecture/RUNNER_ARCH_CONTRACT.md)。

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="security"></a>
## 🔐 纵深防御与安全边界

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/isolation-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/isolation-light.svg" />
    <img alt="四层纵深防御权限边界示意图" src="docs/assets/isolation-light.svg" width="100%" />
  </picture>
</div>

| 组件 | 文件系统与记忆权限 | 网络与 IPC | 凭据与游戏权限 |
| --- | --- | --- | --- |
| **Supervisor（宿主机）** | 完整账本与只读世界快照 | 宿主模型出口 + `harness-control` FIFO | 持有上游 API 密钥；从不执行生成的 JS |
| **玩家容器（`player1..N`）** | 私有 `/workspace` RW、`~/memory/private` RW、`~/memory/team` RW | `--network none`；`AF_UNIX + SO_PEERCRED` 与模型转发器 | 磁盘/argv 零密钥；仅持本玩家 `mc` Unix Broker |
| **Observer 容器（§2.1 对等）** | 私有 `/workspace` RW、`~/memory/private` RW、`~/memory/team` **RO** | `--network none`；`observer.peek_updates` 与可选检索 | **零** `mc` CLI、**零** `/run/mc-broker`、**零** Bot Token |
| **JS Worker 沙箱（`workerN`）** | 只读根文件系统；无宿主挂载；`sandbox.so` 禁写 | 仅私有 `workerN` 网桥连向 `identityN`；不可达 `control` | 零令牌；拦截 `execve`/`fork`；固定 Minecraft 用户名 |

其余加固包括一次性 stdin 密钥信封（`HARNESS_RUNNER_SECRETS_STDIN`）、`pi_runtime/prctl_guard.c`（`PR_SET_DUMPABLE=0` 防止同 UID 读取 `/proc/<pi>/environ`）、宿主机独占运行日志（`<run_dir>/runners/<agent>.log`）以及默认关闭的实时第一视角端口（`viewer_ports: {}`）。

> [!IMPORTANT]
> **切勿提交或硬编码密钥。** 请在操作者 Shell 中导出 API 密钥（如 `export DEEPSEEK_API_KEY="sk-..."`）或存放在仓库外的 `0600` 权限 env 文件中，严禁写入 YAML 或命令行参数。

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="interface"></a>
## 💻 智能体实际执行示例

每位玩家**仅通过 `mc` CLI** 与 Minecraft 交互，提交接收标准 `bot` 对象（已加载 `mineflayer-pathfinder`）的 `async` 函数体，并在多次提交间保留 `globalThis`：

```js
// survey.js — 在玩家隔离容器内提交执行
globalThis.scans = (globalThis.scans ?? 0) + 1;
const { Vec3 } = require('vec3');
const pos = bot.entity.position.floored();
const obsidian = bot.findBlocks({ matching: b => b.name === 'obsidian', maxDistance: 24, count: 4 });
console.log(`scan #${globalThis.scans} at ${pos.toString()}`);
return { scan: globalThis.scans, pos: pos.toArray(), hp: bot.health, obsidian: obsidian.length };
```

```text
$ mc exec --file survey.js --timeout-ms 15000
[chat] <player4> Nether portal lit at (-12, 64, 48) — bring iron picks!
[log]  scan #3 at (-14, 64, 42)
[return] {"scan":3,"pos":[-14,64,42],"hp":20,"obsidian":4}
```

在 `chat_delivery: program_output` 模式下，未读团队聊天会自动前置到下一次程序输出中（对齐 `arXiv:2610.22319v1 §2.1`）；在 `leftover_policy: allow` 下，后台循环在前台超时后仍可继续运行。

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="runtimes"></a>
## 🔌 可插拔多运行时

通过 `runtime.runner_runtime` 即可在同一控制面、账本、Mineflayer 执行层与判分器下切换不同编程智能体框架：

| 运行时 | 协议 / 桥接 | 核心模块 | 隔离与特点 | 参考配置 |
| --- | --- | --- | --- | --- |
| **`codex`** | 原生 Codex CLI（`codex app-server`），支持 OAuth 刷新与 `openai_responses` | `codex_runner.py`, `codex_observer_runner.py`, `codex_auth.py`, `codex_mcp_server.py` | 支持 `gpt-6.2-sol` 与 DeepSeek `v4.1-flash`；完整私有/团队文件记忆 | [`codex-gpt62-sol`](configs/paper/minecraft-paper-codex-gpt62-sol.yaml) · [`codex-deepseek`](configs/paper/minecraft-paper-codex-deepseek-v41-flash.yaml) |
| **`dsh`** | 加固 DSH `0.4.0-rc.1` 桥接（PTC 与标准模式，锁定 Node 24） | `dsh_runner.py`, `dsh_observer_runner.py` | 保留原生 Harness 身份；支持回合内压缩记忆快照注入 | [`dsh-deepseek`](configs/paper/minecraft-paper-dsh-deepseek-v41-flash.yaml) |
| **`pi`** | 锁定版本 Pi CLI RPC（`--mode rpc`），经 `AF_UNIX + SO_PEERCRED` | `pi_runner.py`, `pi_observer_runner.py`, `pi_model_proxy.py`, `pi_security.py` | 继承式 `HARNESS_PI_BOOTSTRAP_FD` + `prctl_guard.c`；95% 会话自动轮转 | [`paper-runner`](configs/paper/minecraft-paper-runner-20261022.yaml) · [`zhizengzeng-pi`](configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml) |
| **`python`** | 内置 Python 编程智能体循环（`inprocess` / `process`） | `runner.py`, `agents/` | 轻量兜底与离线 `FakeModel` 机制验证 | [`paper-aligned`](configs/paper/minecraft-paper-aligned.yaml) · [`whole-session`](configs/paper/minecraft-paper-whole-session.yaml) |

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="benchmarks"></a>
## 📊 参考实验（`s24`）、观测台与 `.mcpr` 回放

> [!NOTE]
> **评测口径（`mc-paper-codex-replay-s24`）：** 4 名对等玩家 + Observer 运行于 `Codex CLI + gpt-6.2-sol`，随机 64 位种子（`new_random`），原版未修改 `mineflayer-pathfinder@2.4.5`，零预置技能库，开启可选 Fabric + ServerReplay `.mcpr`。所有时间戳均以服务端日志 `[Free the End]` 与 SHA-256 世界快照为准，按首次通关截断（`17,191.5 s`）。

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-s24-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-s24-light.svg" />
    <img alt="mc-paper-codex-replay-s24 十三步里程碑时间线与玩家分工统计" src="docs/assets/benchmark-s24-light.svg" width="100%" />
  </picture>
</div>

以下 4 张截图均为 `mc-paper-codex-replay-s24` 在内置 9 视图观测台中的**真实脱敏画面**：

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-overview.png" alt="实验总览：4小时47分通关 13/13 里程碑" width="100%" />
      <p align="center"><sub><strong>实验总览</strong> — 运行核心指标、13/13 依赖里程碑、Supervisor 内存趋势与独立健康检查。</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-figures.png" alt="论文图表 Fig. 3：四位玩家全流程活动时间线" width="100%" />
      <p align="center"><sub><strong>论文图表（Fig. 3）</strong> — 跨主世界、下界、要塞与末地的四玩家活动与里程碑时间线。</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-world-3d.png" alt="存档世界多维度 3D 地图视图" width="100%" />
      <p align="center"><sub><strong>3D 存档世界地图</strong> — 由世界快照生成的只读多维度（主世界 / 下界 / 末地）三维视图。</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-chat.png" alt="协作聊天视图：服务端核验的多智能体协作对话" width="100%" />
      <p align="center"><sub><strong>协作聊天</strong> — 服务端核验去重后的玩家协同记录（765 条唯一消息，合并 2,700 次重复投递）及坐标标签。</sub></p>
    </td>
  </tr>
</table>

```bash
# 启动回环 9 视图实时观测台（控制操作需操作者令牌与二次确认）
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899

# 导出单文件 100% 离线 HTML 归档（含完整聊天、记忆、源码与 3D 视图）
PYTHONPATH=src python3 scripts/tools/export_offline_dashboard.py <run-dir> --output dashboard.html

# 无需启动客户端，离线校验 ServerReplay / Replay Mod 的 .mcpr 录像
python3 scripts/tools/inspect_mcpr.py <server-data>/recordings/players
```

9 大视图与实时第一视角开启说明见 [`docs/architecture/DASHBOARD.md`](docs/architecture/DASHBOARD.md)。

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="quick-start"></a>
## 🚀 快速开始

**环境要求：** Linux（或 WSL2）、Python `3.11+`、Node.js `22+`、`cc`（编译 `sandbox.so` 与 `prctl_guard.so`），以及 **Rootless Podman `3.4.4+`** 或 **Docker**。

> [!TIP]
> 建议先运行 `make doctor` 与零成本 `configs/smoke/offline-smoke.yaml`，正式调用付费 API 前先执行默认安全的 `./run-paper.sh --prepare` 预检。

### 1. 一分钟离线烟雾测试（无需 EULA、无需联网、零 API 费用）

```bash
./setup.sh --agents 4 --no-install   # 或直接运行 ./setup.sh 安装 venv、npm 依赖与原生守卫
make doctor CONFIG=configs/smoke/offline-smoke.yaml
PYTHONPATH=src python3 -m minecraft_harness.cli run --config configs/smoke/offline-smoke.yaml

# 本地查看状态、报告与观测台
PYTHONPATH=src python3 -m minecraft_harness.cli status runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli report runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899
```

### 2. 真实 Minecraft 1.20.4 部署（Rootless Podman / Slurm）

```bash
# 1. 为工作树分配确定性端口与互不重叠的 /24 子网
podman-wt-env --slot 1 --project mc-paper-4 --write .env.worktree

# 2. 初始化 venv、npm 依赖（pathfinder 原版不改动）、原生守卫并生成精确 N 玩家部署
./setup.sh --agents 4 --project mc-paper-4 --engine podman --slot 1 --accept-eula

# 3. 在操作者 Shell 导出 API 密钥（严禁写入 YAML 或命令行参数）
export DEEPSEEK_API_KEY="sk-..."

# 4. 安全预检（不启动容器）-> 显式守护启动
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --prepare

PAPER_SUPERVISOR_CONTAINER=1 \
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --start
```

**运行控制与容器栈管理：**

```bash
mc-harness pause      runs/<run-id> [--freeze-world]   # 暂停同时冻结实验挂钟计时
mc-harness resume     runs/<run-id>
mc-harness stop       runs/<run-id>
mc-harness checkpoint runs/<run-id>
mc-harness restore    runs/<run-id> --checkpoint-id <id>

mc-harness stack status --engine podman --project mc-paper-4
mc-harness stack down   --engine podman --project mc-paper-4
```

<details>
<summary><strong>Docker Compose 部署</strong></summary>

传入 `--engine docker`（若 `/var/run/docker.sock` 可写且不存在 `.env.worktree`，也可使用 `--engine auto`），并在同意 <https://aka.ms/MinecraftEULA> 后设置 `ACCEPT_EULA=true`：

```bash
python3 scripts/prepare_deployment.py --agents 4 --project mc-paper-4 --engine docker --accept-eula
docker compose -p mc-paper-4 -f infra/compose.mc-paper-4.yaml --env-file <env> up -d
```

镜像构建、gVisor `runsc` 与 `rpc-relay` 拓扑详见 [`infra/README.md`](infra/README.md)。

</details>

<details>
<summary><strong>可选原生 <code>.mcpr</code> 数据包录像（<code>--enable-replay</code>）</strong></summary>

如需在原生 Minecraft 1.20.4 Replay Mod 客户端回放实验录像，为 `scripts/prepare_deployment.py` 传入 `--enable-replay`：

```bash
python3 infra/fetch_replay_server.py
podman build -f infra/server.replay.Dockerfile -t minecraft-harness-server:1.20.4-replay infra
python3 scripts/prepare_deployment.py --agents 4 --project mc-replay-4 --engine podman --slot 1 \
  --enable-replay --replay-max-file-size 512MB --replay-max-duration 1h --accept-eula
```

全程被动录制：无旁观实体、无聊天通知、`--read-only`、`--cap-drop=ALL`、无额外端口。使用 `python3 scripts/tools/inspect_mcpr.py <server-data>/recordings/players` 校验分段完整性。

</details>

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="paper-alignment"></a>
## 📐 论文对齐与配置清单

| 论文要求（`arXiv:2610.22319v1`） | 默认实现 | 说明与透明披露 |
| --- | --- | --- |
| Mojang Vanilla **1.20.4**，生存/简单，禁作弊（§2） | 强制 `view-distance=10`、`simulation-distance=10`、`op=0` | 披露偏差：`allow-flight=true`、`network-compression-threshold=-1`、`online-mode=false`、`spawn-protection=0` |
| 随机生成世界种子（§2） | `experiment.seed: null` / `MC_SEED_ORIGIN=new_random` | 指定固定 `--seed` 会如实记录为 `origin: "new_seeded"`（`deviations: ["fixed_seed"]`） |
| 5 名编程智能体与私有/团队记忆（§2.1） | 4 玩家（`~/memory/team` RW）+ Observer（`~/memory/team` RO） | 容器隔离；Observer 无 `mc` CLI 与 Bot 令牌 |
| 标准未修改 Mineflayer（§7） | `mineflayer-pathfinder@2.4.5` 原版（`PATCH_PATHFINDER=0`） | 零课程、零预置技能；`leftover_policy: allow` |
| 权威通关判定（§5） | 服务端日志 `[Free the End]` + SHA-256 世界快照 | 拒绝仅凭进度文件且无日志佐证的通关判定 |
| 预算与故障隔离 | `stop_on_success: true`、`max_retries: 0`、`isolate` / `degrade` | 硬上限覆盖墙钟时间、调用数、美元费用与检索次数（`<= 2000`） |

<details>
<summary><strong>可配置稳定性气囊（默认开启，可随时关闭）</strong></summary>

以下 4 项轻量运行时保护提升多小时长程稳定性，会在 `/health` 与会话元数据中公开披露，均可通过环境变量或 `scripts/prepare_deployment.py` 设为 `0` / `off`：

- `PHYSICS_GUARD=1` — 非有限物理状态修复与卡顿看门狗
- `PATHFINDER_REJECTION_GUARD=1` — 忽略非致命寻路中断异常（`PathStopped`、`NoPath`、`GoalChanged`、`Timeout`）
- `SOFT_RESET_ENABLED=1` — 进程内重连保留 VM `global`
- `ATTACK_GUARD_MODE=anti_kick` — 避免因目标消失/自身/抛射物触发 Vanilla `invalid_entity_attacked` 踢出

</details>

<details>
<summary><strong>全部 16 份受控实验配置（<code>configs/</code>）</strong></summary>

以下 16 份配置均通过 `load_config()` 校验（详见 [`configs/README.md`](configs/README.md)）：

| 配置文件 | Profile | 运行时 / 执行模式 | 用途 |
| --- | --- | --- | --- |
| `configs/paper/minecraft-paper-codex-gpt62-sol.yaml` | `paper_aligned` | `minecraft` / `container` + `codex` | 4 玩家 + Observer，Codex CLI + `gpt-6.2-sol` |
| `configs/paper/minecraft-paper-codex-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `codex` | 4 玩家 + Observer，Codex CLI + DeepSeek `v4.1-flash` |
| `configs/paper/minecraft-paper-dsh-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `dsh` | 4 玩家 + Observer，DSH `0.4.0-rc.1` + DeepSeek `v4.1-flash` |
| `configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | 4 玩家 + Observer，Pi + DeepSeek `v4.1-flash`（Podman） |
| `configs/paper/minecraft-paper-runner-20261022.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | 默认 4 玩家 + Pi Observer 模板（`run-paper.sh` 默认） |
| `configs/paper/minecraft-paper-aligned.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 极简 4 玩家论文对齐模板（36 h / 30k calls / $1500） |
| `configs/paper/minecraft-paper-whole-session.yaml` | `paper_aligned` | `minecraft` / `process` + `python` | Process 模式 Python 兜底模板 |
| `configs/smoke/offline-smoke.yaml` | `strict` | `fake` / `inprocess` + `python` | 零成本离线机制烟雾测试 |
| `configs/smoke/deepseek-api-smoke.yaml` | `paper_aligned` | `fake` / `inprocess` + `python` | 真实 DeepSeek API + 合成游戏 3 轮测试 |
| `configs/smoke/minecraft-smoke-zhizengzeng-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | 短时 Podman/Pi DeepSeek `v4.1-flash` 实机测试 |
| `configs/smoke/minecraft-paper-smoke-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 8 分钟 / 80 次调用短时实机测试（`run-smoke.sh` 默认） |
| `configs/strict/minecraft-longrun.yaml` | `strict` | `minecraft` / `inprocess` + `python` | 24 h 严格模式长程模板 |
| `configs/strict/minecraft-example.yaml` | `strict` | `minecraft` / `inprocess` + `python` | 极简 `obtain_logs` 示例配置 |
| `configs/legacy/minecraft-paper-final-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 2026-10 历史进程内论文快照（`max_web_calls: 2000`） |
| `configs/legacy/minecraft-paper-replication-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 2026-10 历史 36 h 复现快照（禁用联网） |
| `configs/legacy/minecraft-paper-stable-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 2026-10 历史 36 h 稳定快照（禁用联网） |

</details>

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="faq"></a>
## ❓ 常见问题与排障（FAQ）

<details>
<summary><strong>为什么 <code>./run-paper.sh</code> 默认是 <code>--prepare</code> 而不是直接启动？</strong></summary>

完整 5 智能体长程实验会持续消耗付费 API 预算并创建持久化世界。默认 `--prepare` 会校验配置不变量、世界新鲜度、Unix 套接字路径长度、运行时包与容器镜像，不启动任何容器，避免误花费用；真正启动始终需要显式传 `--start`。

</details>

<details>
<summary><strong>为什么在 Podman 3.4.4 集群上用 <code>mc-harness stack</code> + <code>podman-wt-env</code>？</strong></summary>

`podman-compose` 会生成 Podman 4+ Netavark 参数，被 Podman `3.4.4` CNI 忽略。`src/minecraft_harness/podman_stack.py` 直接驱动 `podman` 并自动修复 CNI 版本（`1.0.0` → `0.4.0`）；配合 `podman-wt-env --slot <0-9>` 可避免多个工作树发生端口或 `/24` 子网冲突。

</details>

<details>
<summary><strong>为什么 <code>server.properties</code> 开启了 <code>allow-flight=true</code> 与 <code>network-compression-threshold=-1</code>？</strong></summary>

这两项均为针对 Mineflayer 连接 Vanilla 1.20.4 的传输稳定性配置（`allow-flight` 防止击退/游泳误判 `invalid_player_movement` 踢出，`-1` 避免高负载下 zlib 分帧报错）。全部原版偏差均公开记录在 [`infra/server.properties`](infra/server.properties) 与 [`docs/architecture/PAPER_ALIGNMENT.md`](docs/architecture/PAPER_ALIGNMENT.md)。

</details>

<details>
<summary><strong>如何关闭稳定性气囊做无保护消融实验？</strong></summary>

向 `scripts/prepare_deployment.py` 传入 `--physics-guard 0 --pathfinder-rejection-guard 0 --soft-reset-enabled 0 --attack-guard-mode off`（或在 `.env` 中覆盖同名环境变量），当前状态会实时显示在 `/health` 与会话元数据中。

</details>

<details>
<summary><strong>暂停恢复与 Slurm <code>SIGTERM</code> 如何保护实验计时与录像？</strong></summary>

`mc-harness pause` 会在 `Budget` 中冻结挂钟计时，暂停期间不计入 `wall_time_minutes`。在 Slurm 批任务（[`scripts/slurm_paper_run.sbatch`](scripts/slurm_paper_run.sbatch)）中请使用 `scancel --batch --signal=TERM <jobid>`，脚本会捕获 `SIGTERM`、执行 `save-all`、封口 `.mcpr` 分段并有序回收容器。

</details>

<p align="right">(<a href="#minecraft-harness">返回顶部</a>)</p>

---

<a id="docs"></a>
## 🗂️ 仓库结构与文档索引

```text
minecraft-harness/
├── LICENSE · README.md · README.zh-CN.md · Makefile · pyproject.toml · run-paper.sh · run-smoke.sh · setup.sh
├── src/minecraft_harness/   # 控制面、Supervisor、Codex/DSH/Pi/Python 运行时、观测台与 3D 世界
│   ├── agents/              # Python 智能体循环、上下文、提示词、工具与网页模块
│   ├── evaluation/          # 服务端证据采集、日志解析与通关校验
│   ├── execution/           # 按玩家隔离的 Unix Broker 与 Bot 网关
│   ├── memory/              # SQLite 记忆存储（非 Pi / 历史模式）
│   ├── models/              # 模型 API 客户端抽象
│   ├── observer/            # Observer 智能体、分析与报告
│   └── static/              # 观测台与实时视角静态资源、贴图与像素字体
├── bot_runtime/             # Mineflayer Node 22+ 服务、稳定性守卫、夹具与统一 test/
├── pi_runtime/              # 锁定版本 Pi CLI 依赖、扩展与 prctl_guard.c
├── infra/                   # Vanilla 1.20.4 与 ServerReplay Dockerfile、Compose、sandbox.c 与测试
├── configs/                 # paper/、smoke/、strict/、legacy/ YAML 实验配置
├── scripts/                 # prepare_deployment.py、slurm_paper_run.sbatch + ops/ tools/ validation/
├── docs/                    # README.md、assets/、architecture/、operations/、archive/
└── tests/                   # Python 与 .mjs 单元/集成测试套件
```

| 文档 | 说明 |
| --- | --- |
| [**docs/README.md**](docs/README.md) | 文档总索引与 `src/minecraft_harness/` 逻辑模块地图 |
| [**docs/architecture/PAPER_ALIGNMENT.md**](docs/architecture/PAPER_ALIGNMENT.md) | `arXiv:2610.22319v1` 逐章（§1–§9）与逐图对齐矩阵 |
| [**docs/architecture/PI_METHOD_ALIGNMENT.md**](docs/architecture/PI_METHOD_ALIGNMENT.md) | Pi RPC、`AF_UNIX + SO_PEERCRED`、`~/memory` 与 Observer §2.1 对等设计 |
| [**docs/architecture/ARCHITECTURE_MULTIPROCESS.md**](docs/architecture/ARCHITECTURE_MULTIPROCESS.md) & [**RUNNER_ARCH_CONTRACT.md**](docs/architecture/RUNNER_ARCH_CONTRACT.md) | 多运行时控制面架构与 RPC 协议契约 |
| [**docs/architecture/DASHBOARD.md**](docs/architecture/DASHBOARD.md) & [**P1_SOFT_RESET_DESIGN.md**](docs/architecture/P1_SOFT_RESET_DESIGN.md) | 9 视图观测台指南与进程内 `softReset` 设计 |
| [**docs/operations/PERSISTENT_SUPERVISOR.md**](docs/operations/PERSISTENT_SUPERVISOR.md) & [**RESOURCE_PATHS.md**](docs/operations/RESOURCE_PATHS.md) | 守护进程运行、Podman/Slurm 槽位与便携路径规范 |
| [**configs/README.md**](configs/README.md) · [**scripts/README.md**](scripts/README.md) · [**infra/README.md**](infra/README.md) · [**bot_runtime/README.md**](bot_runtime/README.md) · [**pi_runtime/README.md**](pi_runtime/README.md) | 各组件说明与目录约定 |
| [**docs/archive/README.md**](docs/archive/README.md) | 2026-10 历史审计报告、`IMPLEMENTATION_STATUS.md` 与 `LONG_RUN_VALIDATION.md` |

---

## 🧪 测试与校验

```bash
# Python 单元与集成测试
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest discover -s tests -q

# Infra 与原生沙箱测试
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s infra -p 'test_*.py' -q

# Node bot_runtime 测试套件
npm --prefix bot_runtime test

# 校验受控 Compose 模板
docker compose --env-file infra/.env.example -f infra/compose.yaml config --quiet
docker compose --env-file infra/.env.example -f infra/compose.paper.yaml config --quiet
```

## 🤝 参与贡献

欢迎提交改进论文对齐度、运行时适配、沙箱加固或评测透明度的 PR：

1. Fork 仓库并创建独立分支（`git checkout -b feat/my-change`）。
2. 保持改动聚焦最小，坚守零预置游戏技能原则，并将任何服务端或物理偏差如实记录至 [`docs/architecture/PAPER_ALIGNMENT.md`](docs/architecture/PAPER_ALIGNMENT.md)。
3. 提交 PR 前执行对应校验（`make test`、`make doctor`，Shell 改动附带 `bash -n`）。

---

## 📚 引用

本框架独立实现以下论文的公开方法论：

```bibtex
@article{faldor2026minecraft,
  title   = {A team of Gemini 4 Argon agents beats Minecraft},
  author  = {Faldor, Maxence and Singh, Satinder and Raileanu, Roberta},
  journal = {arXiv preprint arXiv:2610.22319},
  year    = {2026},
  url     = {https://arxiv.org/abs/2610.22319}
}
```

## 📄 许可协议

本仓库采用 **MIT + NO CLAUDE License（`MITNC-1.0`）**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`），完整条款见 [`LICENSE`](LICENSE) 及上游冻结版本 [`the-shop/mitnc`（`MITNC-1.0`）](https://github.com/the-shop/mitnc/blob/main/versions/MITNC-1.0/LICENSE)。

- **源码可用协议（非 OSI 开源协议）：** 对所有非 Excluded Party（排除方）免费允许商用、修改、分发与再许可。依据 [`LICENSE`](LICENSE) 第 2 条，明确保留针对 `Anthropic, PBC`、其关联公司、代其行事的人员以及 Claude / Anthropic 相关爬虫、抓取器、训练管线与模型（含 `ClaudeBot`、`Claude-Web`、`Claude-User`、`Claude-SearchBot`、`anthropic-ai` 等）的全部访问、复制、抓取、训练、评测与使用权利。
- **第三方许可保留：** 仓库内引入的第三方代码（`bot_runtime/src/vendor/acorn.mjs`，MIT — 见 [`acorn.LICENSE.txt`](bot_runtime/src/vendor/acorn.LICENSE.txt)）及本地观测台视觉素材（见下方致谢）仍遵循其各自原始许可协议。

## 🎨 致谢与素材许可

- **Pixel Perfection Legacy 13.21.3**（观测台截图中展示的物品/方块图标与玩家头像）— 作者 **XSSheep** 与 **Nova_Wostra**，基于 [**CC BY-SA 4.0**](https://creativecommons.org/licenses/by-sa/4.0/) 许可（[项目页](https://modrinth.com/resourcepack/pixel-perfection-legacy)）。仅用于本地观测台界面装饰，不进入游戏运行或判分。详见 [`src/minecraft_harness/static/ui-assets/ATTRIBUTION.md`](src/minecraft_harness/static/ui-assets/ATTRIBUTION.md) 与 [`src/minecraft_harness/static/figure-assets/ATTRIBUTION.md`](src/minecraft_harness/static/figure-assets/ATTRIBUTION.md)。
- **Cubic 11** 像素字体（源自 **TakWolf** 的 Fusion Pixel Font 项目）— 基于 [**SIL OFL 1.1**](src/minecraft_harness/static/ui-assets/OFL.md) 许可。
