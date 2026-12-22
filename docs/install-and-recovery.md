# 安装与恢复

## 选择下载文件

在 [v3.0.0 发布页](https://github.com/hmmgotit/RuoCun/releases/tag/v3.0.0) 按用途选择一个下载文件。想直接用桌面窗口和终端，下载第一项即可。

| 文件 | 用途 |
| --- | --- |
| [RuoCun-Desktop-v3.0.0-win-x64.zip](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/RuoCun-Desktop-v3.0.0-win-x64.zip) | Windows x64 便携包，内含 CPython 3.11.9、Electron 和若存终端 |
| [ruocun-3.0.0-py311-none-win_amd64.whl](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/ruocun-3.0.0-py311-none-win_amd64.whl) | 在独立 CPython 3.11 环境安装 Windows x64 终端版 |
| [ruocun-3.0.0.tar.gz](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/ruocun-3.0.0.tar.gz) | Python 源码发行包。桌面源码请看 [v3.0.0 标签](https://github.com/hmmgotit/RuoCun/tree/v3.0.0/desktop) |

可下载 [SHA256SUMS](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/SHA256SUMS)，在下载目录运行下列命令，将输出与清单中同名文件的摘要逐字核对。其他附件可替换文件名。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\RuoCun-Desktop-v3.0.0-win-x64.zip'
```

## 桌面便携包

1. 安装 [Git for Windows](https://gitforwindows.org/)。完整解压 ZIP，保留目录结构。
2. 首次使用双击 `首次配置.cmd`，选定项目，在中文终端向导中配置模型服务、账户和项目信任。已有可用配置时可直接启动。
3. 双击 `若存.exe`，点击「添加项目」选择目录。再次启动会切回已打开的窗口。需要终端时运行 `若存终端.cmd`。

便携包只携带程序和运行环境。账户与会话沿用当前用户的配置，复制程序目录不会迁移这些数据。桌面偏好、项目列表和草稿保存在 `%LOCALAPPDATA%\RuoCunDesktop`。更多操作见[桌面指南](../desktop/README.md)。

## 独立安装终端版

在 Windows x64 安装 CPython 3.11。下载 wheel 后在下载目录打开 PowerShell。

```powershell
$venvPath = Join-Path $env:LOCALAPPDATA 'RuoCun/venv-3.0.0'
py -3.11 -m venv $venvPath
$ruocunPython = Join-Path $venvPath 'Scripts/python.exe'
$wheel = '.\ruocun-3.0.0-py311-none-win_amd64.whl'
& $ruocunPython -I -X utf8 -m pip install $wheel
& $ruocunPython -I -X utf8 -m pip check
& $ruocunPython -I -X utf8 -m ruocun --version
& $ruocunPython -I -X utf8 -m ruocun --help
```

首次运行时，在向导中选择服务商、配置模型账户并确认是否信任当前项目。用 `/doctor` 查看配置、平台能力和当前沙箱模式，用 `/lang zh` 切换中文。将 `--cwd` 指向目标项目目录。新安装默认采用 Auto，获准的 Shell 命令在当前用户的宿主环境运行。

```powershell
& $ruocunPython -I -X utf8 -m ruocun --cwd 'C:\path\to\project'
```

开启沙箱后，Windows 原生受管 Shell 使用 Microsoft MXC v1.1.0 的 `wxc-exec.exe`。缺少执行器时，受管命令会报告具体原因。[MXC 下载与配置](windows-sandbox.md)

```powershell
& $ruocunPython -I -X utf8 -m ruocun --cwd 'C:\path\to\project' --sandbox
```

终端会话可用 `/sandbox on`、`/sandbox off` 切换执行位置，用 `/sandbox` 查看状态。权限模式由 `/mode` 单独选择。桌面版在输入框下方点击「Shell · 宿主机」开启沙箱，选择按项目保存，自检失败时需重新检测或明确关闭。

离线安装需要若存 wheel 和 Python 依赖。目标机器要在沙箱中运行 Windows 原生 Shell 时，一起带上独立的 MXC 执行器。先保存 [v3.0.0 的依赖锁文件](https://github.com/hmmgotit/RuoCun/blob/v3.0.0/requirements-runtime-win311.lock)，在 Windows x64 的 Python 3.11 环境里下载对应的依赖，再从本地安装。

```powershell
py -3.11 -m pip download --only-binary=:all: --require-hashes -r requirements-runtime-win311.lock --dest wheelhouse
# 复制 wheelhouse、锁文件和若存 wheel 后，在目标机器运行
& $ruocunPython -I -X utf8 -m pip install --no-index --find-links wheelhouse --require-hashes -r requirements-runtime-win311.lock
& $ruocunPython -I -X utf8 -m pip install --no-index --no-deps $wheel
```

## 继续会话

若存把会话与配置存在用户目录下的 `.ruocun`。回到同一个项目，用 `--continue` 继续最近的未完成会话，或加上会话 ID 打开指定历史记录。也可以在交互界面用 `/resume` 选择会话。运行 `/recovery` 可查看需要核对的未决操作。

恢复会话时可以继续查看历史对话和留存的工具结果。新启动的受管命令遵循当前会话的沙箱开关。恢复后可在终端用 `/sandbox` 核对执行位置，或查看桌面输入框下方的 Shell 状态。

### 回答生成中断

以下规则从 2.6.2 开始适用。

回答达到输出上限、传输中断、缺少结束信号或长时间没有新内容时，若存会尝试继续当前任务。普通正文优先逐字核对最后 128 个字符，较短时核对全部已有正文。若模型从附近的行首开始复述，若存会等这一段接收完，再核对 64 到 256 个字符的重合部分。该片段必须在两边都只出现一次，不能只有空白。通过核对后只显示新增内容。

如果遇到连续两次复述同一段长尾文，或者无法确认衔接位置，若存会保留已核对的正文，尽量从行首选取片段让模型再试。连续两次没有有效进展时，若存会请模型重写整篇，并标明完整回答的起点。结构化回答只交付最终结果。续写提示和错误的拼接尝试不写入正式对话。

工具调用生成中断时，整批调用都不会进入工具钩子或授权环节。若存请模型拆小操作，已有文件优先用局部 `Edit`。若需创建超长新文件，模型可把多段内容临时放在内存中。路径和序号核对后，完整内容按一次普通 `Write` 申请授权。目标已存在或参数改变时拒绝这次分段写入。进程退出会丢弃尚未提交的分段。

每个模型步骤最多额外请求 5 次，同一回合最多额外请求 20 次，其中子代理合计最多使用 15 次。传输重试和恢复所需的摘要请求也会占用额度，可能产生额外费用。已知费用达到显式硬预算时停止，费用未知时仍受次数限制。取消、明确拒绝或内容过滤会停止自动尝试。若收到新的用户输入，下一次恢复前会优先处理新输入。

在原项目用 `--continue` 打开未完成会话且没有附加新指令时，若存会核对原输入、账户、模型、工作区、工具权限及未决操作。满足条件的模型生成每回合最多跨重启自动接续 3 次。每次发起请求前保存进度标记，捕获中断后保存可信草稿。硬退出可能发生在保存前，此时部分已显示文字可能再次生成。无法安全继续时请用 `/recovery` 查看已有记录。

### 已经派发的工具

若存会优先核验 Windows 原生受管 Shell 的原始回执，也会核对有恢复记录的内置 `Write` 和 `Edit`。如果文件已达到预期内容，若存会保存这次核验的结论。如果文件发生冲突，提示会列出已有证据，并给出接受现状或保留未决记录的选项。

已派发的工具沿用单独的回执核验流程。重新打开原会话时，每个中断的工具回合最多自动接续一次。账户与权限仍匹配、回合未取消时，若存先查证原工具结果。证据齐备后，从下一步按正常权限继续。

对于有合并材料的单处 `Edit`，如果预期改动可以精确定位并保留你在同一文件中的其它改动，若存会在支持文件事务的 Windows 本地文件系统上自动合并，然后续跑。两边对同一处有不同改法，或无法保护写回时的文件版本，若存会只读核验，给出差异、候选和卡点。系统核验通过后才恢复正常权限。

如果核验仍无法确认，若存会保存已有结果和阻塞原因。结果不明的写操作保持未决，之后打开同一会话也不会再次自动接续。可用 `ruocun --continue <会话 ID> /recovery` 查看已保存的核验说明、冲突证据和可选处置。

```powershell
& $ruocunPython -I -X utf8 -m ruocun --cwd 'C:\path\to\project' --continue
```

## 更新和回退

便携版升级前，等待任务完成或停止任务并退出桌面和终端，备份 `.ruocun`、项目记忆和 `%LOCALAPPDATA%\RuoCunDesktop`。将新版解压到新目录，保留旧包。需要回退时退出新版，使用旧版程序和对应的数据备份。

独立终端版按以下步骤升级。

1. 先用 `/tasks` 查看后台任务，等待完成或停止后用 `/exit` 退出。
2. 备份用户目录下的 `.ruocun` 整个目录，包括会话数据库及其伴随文件。保留项目内的 `.ruocun/memory`。若另用 `--config` 指定配置文件，也一起备份。跨 Windows 用户恢复时，通过向导重新录入系统凭据。
3. 在新的虚拟环境安装新包并运行 `pip check`。保留旧环境和旧数据备份。
4. 需要回退时，退出相关程序，用旧虚拟环境配合同版本的数据备份重新启动。遇到旧会话格式迁移提示，先读 `--help` 中 `--upgrade-session` 的用法。[v2.3.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.3.0) · [v2.2.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.2.0) · [v2.1.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.1.0) · [v2.0.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.0.0)

从 v2.2.0 升级后，原有 Markdown 记忆继续加载。在要积累工程经验的项目中运行 `/memory project enable`。如需从旧会话提取经验，可选定会话或时间范围补录。[工程记忆用法](memory-design.md)

卸载时，对安装若存的虚拟环境运行 `python -m pip uninstall ruocun`。写入范围和审批规则见 [Windows MXC 沙箱](windows-sandbox.md)。
