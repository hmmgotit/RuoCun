<div align="center">

# 若存 RuoCun

**可在 Windows 桌面和终端使用的 Coding Agent**

[![发布 v3.0.0](https://img.shields.io/badge/Release-v3.0.0-23604B)](https://github.com/hmmgotit/RuoCun/releases/tag/v3.0.0)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](docs/install-and-recovery.md)
[![Windows x64 安装包](https://img.shields.io/badge/Windows-x64-2563A8)](docs/install-and-recovery.md)
[![MIT 许可证](https://img.shields.io/badge/License-MIT-596575)](LICENSE)

[![中文课程 21 章](https://img.shields.io/badge/%E4%B8%AD%E6%96%87%E8%AF%BE%E7%A8%8B-21_%E7%AB%A0-23604B)](https://hmmgotit.github.io/RuoCun/learning/课程学习地图.html)
[![Terminal-Bench 2.1 项目自测 71/89](https://img.shields.io/badge/TB_2.1_%E8%87%AA%E6%B5%8B-71%2F89-245BA7)](docs/benchmark/README.md)
[![v2.0.0 离线验证 1,983 项通过](https://img.shields.io/badge/v2.0.0_%E7%A6%BB%E7%BA%BF%E9%AA%8C%E8%AF%81-1983_%E9%80%9A%E8%BF%87-31734D)](https://github.com/hmmgotit/RuoCun/releases/tag/v2.0.0)

**[下载 Windows x64 桌面版](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/RuoCun-Desktop-v3.0.0-win-x64.zip)** · [快速开始](#快速开始) · [桌面使用指南](desktop/README.md) · [中文课程](https://hmmgotit.github.io/RuoCun/learning/课程学习地图.html)

</div>

若存可以在你的项目中阅读代码、修改文件、运行测试，并在下次打开时接续历史会话。v3.0.0 新增 Windows 桌面窗口，和终端共用 Python 引擎、账户与会话记录。

## 桌面版上手

1. 安装 [Git for Windows](https://gitforwindows.org/)，下载并完整解压[桌面便携包](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/RuoCun-Desktop-v3.0.0-win-x64.zip)。包内含 CPython 3.11.9 和 Electron。
2. 首次使用请双击 `首次配置.cmd`，选择项目，在中文终端向导中配置模型账户、确认项目信任。已有可用配置的用户可以跳过。
3. 双击 `若存.exe`，添加项目并发送任务。要使用终端，可双击同目录的 `若存终端.cmd`。

桌面版一次执行一个主任务。运行时可以浏览其他会话、写草稿、审批或停止任务。模型提供的思考文字、分析摘要、工具和子代理进展分段显示。按 `Ctrl+Shift+G` 只读审查本轮文件变化。点击模型左侧的圆环可查看当前上下文、会话累计预估费用和缓存命中率。

新项目的受管 Shell 默认在宿主机执行。需要沙箱时另装 [Microsoft MXC 1.1.0](docs/windows-sandbox.md)，再从输入框下方按项目开启。模型调用可能产生费用，桌面默认启用的受控学习也可能增加调用，可在设置中关闭。[安装与恢复](docs/install-and-recovery.md) · [v3.0.0 发布页](https://github.com/hmmgotit/RuoCun/releases/tag/v3.0.0) · [SHA256SUMS](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/SHA256SUMS)

## 终端与源码学习

<p align="center">
  <img src="docs/assets/ruocun-welcome-demo.gif" alt="若存的原生欢迎形象，以及在 Windows Terminal 中验证普通价 180 元、会员价 200 元的过程">
</p>
<p align="center"><sub>折扣案例 · Windows Terminal 实录 · 本地模拟模型响应</sub></p>

这套 21 章中文学习笔记面向写过代码、调过 API、大致了解 function calling 的读者。每章结合源码和项目案例，讲清 Agent harness 的关键设计与取舍，说明为什么这样选、条件变了该怎么判断。学完能用具体例子回答相关面试题。

以下评测记录保留各自的模型、版本和测试条件，未对 v3.0.0 重新跑分。

## v2.6.0 跨题记忆对照

在由 CL-Bench Codebase Adaptation 派生的 19 题评测中，若存 v2.6.0 的冻结候选开启跨题记忆后 **19/19 通过，151 个官方步骤，累计奖励 15.700**。

| 评测配置 | 通过数 | 官方步数 | 累计奖励 |
| --- | ---: | ---: | ---: |
| 若存 v2.6.0 开启跨题记忆 | 19/19 | 151 | **15.700** |
| 若存 v2.6.0 关闭跨题记忆 | 18/19 | 180 | 14.075 |
| DSH 开启组 | 19/19 | 200 | 14.475 |
| DSH 关闭组 | 19/19 | 242 | 13.425 |
| 若存 v2.5.1 历史有状态组 | 18/19 | 224 | 13.225 |
| 若存 v2.5.1 历史无状态组 | 19/19 | 232 | 13.675 |

若存同版开启比关闭多通过 1 题、少 29 步、多 1.625 分。DeepSeek Harness（DSH）对照沿用本轮模型、题面、题序、裁判和官方计步。v2.5.1 历史轮使用含部分实现提示的上游原题面，跨版本分差作描述性比较。[评测方法与比较边界](docs/cl-bench-memory-v260.md)

## 五题缓存对照

**五道同题实测，若存输入缓存命中率 99.34%，DeepSeek Harness 为 99.07%。**

| Terminal-Bench 2.1 任务 | 若存 | DeepSeek Harness |
| --- | ---: | ---: |
| `cobol-modernization` | 99.57% | 99.20% |
| `db-wal-recovery` | 98.71% | 95.70% |
| `multi-source-data-merger` | 98.44% | 97.04% |
| `adaptive-rejection-sampler` | 99.18% | 99.17% |
| `bn-fit-modify` | 98.54% | 96.32% |
| **按输入 Token 加权** | **99.34%** | **99.07%** |

每个框架每题各跑一次。若存通过 5 题，DeepSeek Harness 通过 4 题。已确认用量按低峰价折算，分别约为 ¥1.66 和 ¥1.82。命中率按命中的输入 Token 占比计算，费用还取决于未命中的输入和输出量。[实验口径与用量表](docs/benchmark/README.md#五道同题的缓存命中)

前缀缓存会复用已经处理过的输入。若存把每轮可能变化的目录快照放在请求尾部，让前面的内容更容易复用。[第 15 章 · 两次请求开头一样，模型服务能复用多少计算](https://hmmgotit.github.io/RuoCun/learning/revised/prefix-cache.html)

## Terminal-Bench 2.1

**在 Terminal-Bench 2.1 项目自测中，若存通过 71 / 89 项任务（79.78%）。与官方榜的 Codex + GPT‑6 Astra（xhigh，85.8%）相差约 6 个百分点，按 89 题折算约 5 题。**

89 题共记录 4,927 次 API 请求，其中 4,922 次有确认用量。按这些请求的输入 token 汇总，**缓存命中率为 99.22%**（348,210,560 / 350,961,719）。先计算每题的缓存命中率，再对 89 题等权平均，得到 **98.82%**。

89 题自测使用 DeepSeek 官方模型 **DeepSeek-V4.1-Flash-1017**，API 模型名为 `deepseek-flash`，主请求配置为 `max`。五题缓存对照的双方也使用该模型，前三题的主请求配置为 `high`，后两题为 `max`。 [模型版本](https://api-docs.deepseek.com/updates/#deepseek-v41-flash-1017-update) · [五题对照条件](docs/benchmark/README.md#五道同题的缓存命中)

上方的折扣案例录于 v1.0.0，使用本地模拟模型响应。89 题和五题缓存对照的历史制品与条件见[测评记录](docs/benchmark/README.md)。v2.0.0 的 **1,983 项离线验证**使用合成回包和本地对照。 [发布验收记录](https://github.com/hmmgotit/RuoCun/releases/tag/v2.0.0)

Terminal-Bench 2.1 是第三方基准，通过 Harbor 在独立容器中评测 Agent，任务覆盖系统管理、安全、数据科学、科学计算、调试和机器学习等领域。89 道题的最终成绩、判分来源和可公开的用量数据均可查阅。[Harbor](https://www.harborframework.com/) · [评测报告](docs/benchmark/README.md) · [逐题 CSV](docs/benchmark/results.csv) · [精简 XLSX](docs/benchmark/terminal-bench-2.1.xlsx)

若存 89 题的已确认模型用量按 DeepSeek 低峰价估算为 **¥31.07**，按高峰价估算为 **¥62.15**，分别约为 **Codex + GPT‑6 Astra（xhigh）榜单总费用的 0.52% 和 1.04%**。榜单的 **$888.54** 按 2026 年 11 月 18 日中间价（1 美元兑 6.7118 元）折合 **¥5,963.70**。

若存按历史测评每题一个选定的有效结果汇总，其中 5 次请求缺少模型用量。官方榜单汇总多次试验，两边使用的模型和试次数有差异。 [成本与评测口径](docs/benchmark/README.md#与官方榜单对照) · [Harbor 官方榜单](https://hub.harborframework.com/datasets/terminal-bench/terminal-bench-2-1/latest?leaderboard=main&tab=leaderboard) · [人民币汇率中间价](https://www.chinamoney.com.cn/chinese/bkccpr/index.html?tab=2)

<details>
<summary>查看 Terminal-Bench 2.1 历史榜单原图</summary>

![Terminal-Bench 2.1 历史榜单，列出各条目的 Agent、模型、得分和费用](docs/benchmark/leaderboard.png)

</details>

## 上下文与记忆

### 压缩之后，原始测试回执还能找回来吗？

调试跑了几十轮，构建和测试日志把上下文挤满了。若存会把消息、工具定义和输出余量一起纳入预算，先裁剪特别长的工具输出，仍超预算才摘要较早的对话。生成摘要时保留近期消息，工具调用和对应结果按组处理。

新视图和原文索引一起写入 SQLite，确认保存后才切换。想核对「会员价测试失败」的细节，可按归档 ID 用 `ArchiveRead` 回查原始测试输出。压缩失败时保留原视图。压缩策略参考 DeepSeek Harness 的 `compaction-basic`。 [上下文设计](docs/context-management.md)

### 以前修过的坑，换个任务还能用吗？

比如上次分页遇到空页时提前退出了。可以把经验记成「空页仍有下一页游标时，继续翻页」，并附上空页后成功读到下一页的测试证据。遇到相似任务，先核对当前接口是否仍遵循这个规则，再跑相应用例确认。

从 v2.3.0 起，默认使用新版记忆实现，普通 CLI 启动时仍加载已有记忆。用 `/memory project enable` 在当前工作区开启工程记忆，跨会话复用规则、失败线索和验证结果。用 `/memory project status` 查看来源范围、占用和检索状态。[记忆设计与操作](docs/memory-design.md)

## v2.4.2 的崩溃恢复

重新打开原会话后，若存会核验留存的 Shell 回执和文件结果。证据和原授权齐备时，最多自动接续一次。有可信合并材料的单处 `Edit` 可以保留双方改动并续跑，同一处有不同改法时可以用 `/recovery` 查看差异和候选。[安装与恢复](docs/install-and-recovery.md)

## v2.4.3 的工具审批与 Shell 沙箱

新安装首次启动使用 Auto，受管 Shell 在当前用户的宿主环境运行。已有的用户级 Default 和受信项目的 Default 设置继续生效。`/mode` 可切换 Default（人工审批）、Auto（AI 审批）、全权放行和 Plan（只读规划）。用 `/plan` 进入规划，批准方案时会显示恢复的执行模式。工具与动作的显式 deny 在四种模式都生效。例如可用 `/permissions add deny Action(git.push)` 禁止专用推送工具和能够识别的 Shell 推送。

用 `--sandbox` 启动时启用系统沙箱，或在会话中用 `/sandbox on`、`/sandbox off` 切换。`/sandbox` 查看当前状态。权限模式和沙箱开关分别保存于当前会话的运行状态。项目规则扩大免审范围后，用 `/permissions review` 查看具体变更，再输入显示的批量认可命令。[权限与沙箱](docs/windows-sandbox.md)

## v2.4.0 的桌面终端

使用 DeepSeek 官方 Flash、Pro 时，可在底部查看本轮估算费用和会话累计缓存命中率。默认收起思考和工具详情，按 `Ctrl+O` 展开或收起。网页搜索会说明来源受限的原因，新闻查询还会尝试匹配的发布方订阅源。[更新日志](CHANGELOG.md)

## 快速开始

桌面用户请看[桌面版上手](#桌面版上手)。如需独立安装终端版，请在 Windows x64 上安装 CPython 3.11，下载 [wheel](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/ruocun-3.0.0-py311-none-win_amd64.whl)，在文件所在目录打开 PowerShell。历史版本见[全部发布记录](https://github.com/hmmgotit/RuoCun/releases)。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\ruocun-3.0.0-py311-none-win_amd64.whl
.\.venv\Scripts\python.exe -m ruocun --cwd "C:\path\to\project"
```

启用沙箱后，Windows 原生命令使用 Microsoft MXC，Linux 使用 Bubblewrap，macOS 使用 Seatbelt。Windows 上显式选用 Linux 测试环境时，前台 Bash 可在 WSL2 内使用 Bubblewrap。所选后端不可用时，本条命令停止并报告原因。[Windows 沙箱与本地服务测试](docs/windows-sandbox.md)

三个原生后端都支持前台报告导出。例如用 `stdoutFile` 指定报告的新文件路径后，若系统沙箱在生成器启动前拒绝创建该文件，可以为原命令单独申请一次宿主执行。Default 询问用户，Auto 按宿主权限重新审批，全权放行遵守硬性限制，Plan 阻止执行。下一条命令继续使用原沙箱设置。[报告导出与审批条件](docs/windows-sandbox.md#将报告直接写入新文件)

需要在测试中连接自己启动的 TCP 服务时，Linux 和显式 WSL2 支持请求私有回环。Windows 原生 MXC 和 macOS Seatbelt 会在启动前说明这项能力不可用。Windows 原生 MXC 默认禁止容器内自连，依赖本机连接的 Python `asyncio` 程序即使离线也可能超时。详见 [Windows 沙箱说明](docs/windows-sandbox.md)。在 macOS 上，带额外目录授权、显式时限、输出文件的命令及 Monitor 还要接受进程组约束。依赖 `posix_spawn` 启动子程序的工具在这些调用里可能报权限错误。

第一次启动时，终端引导会设置模型服务、API 密钥和工作目录信任。想知道一条用户请求怎样经过模型、工具和结果回流，可以直接读[第 1 章的一次查价案例](https://hmmgotit.github.io/RuoCun/learning/revised/task-loop.html)。

[安装、更新与恢复](docs/install-and-recovery.md) · [从源码构建](docs/development.md)

## 许可证

若存原创内容采用 MIT 许可证。第三方材料的来源与许可见附带声明。[若存开源许可](LICENSE) · [来源说明](NOTICE.md) · [第三方许可证](THIRD-PARTY-LICENSES.txt)
