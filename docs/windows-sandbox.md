# Windows 命令沙箱

开启沙箱后，Windows 原生 Bash、Monitor 和子代理命令通过权限检查后在 MXC ProcessContainer 中运行。需要 Linux 工具的前台测试可以使用下文的 WSL2 模式。依赖缺失、摘要不匹配或宿主无法执行策略时，若存拒绝启动该命令。

## 独立固定依赖

从[微软 MXC v1.1.0 官方发行包](https://github.com/microsoft/mxc/releases/tag/v1.1.0)获取 Windows x64 `wxc-exec.exe`。它作为独立依赖安装，若存 wheel 继续使用标准 Python 包形式。

Windows x64 `wxc-exec.exe` 的 SHA256 为：

`cb8f9253a2288bbb5e980d63216068ea3b640ebaf845ba3fccc0d3fe822f7a0d`

在本次启动的 PowerShell 中设置：

```powershell
$env:RUOCUN_MXC_EXEC = 'D:\tools\mxc-1.1.0\bin\x64\wxc-exec.exe'
python -m ruocun --sandbox
```

将路径替换为实际解包位置。未设置时，若存从 `~/.ruocun/dependencies/mxc/1.1.0/bin/x64/wxc-exec.exe` 查找执行器。

该程序负责本地受限进程启动。目标机器须支持该次任务所需的 MXC 策略。

若存的私有状态目录要求当前 Windows 用户是所有者。使用内置 Administrator 的提升会话时，系统可能将新目录的所有者设为 Administrators 组，若存会拒绝使用此类目录。日常启动请使用普通用户会话。

## 写范围与批准

默认可写范围为用户打开的项目根和专用临时目录。启动目录和命令内的 `cd` 决定相对路径。例如，从项目的 `server` 运行生成器，可以写入同级的 `client`。凭据、控制配置、执行器、Python 运行时及会话恢复材料继续受保护。

命令可用 `additionalWriteDirectories` 请求额外可写目录。审批显示命令和实际目录。内置文件工具可以只批准任务点名的目标文件。`/tasks` 显示后台命令的状态。

Windows Shell 的临时文件和 pip/npm/Maven/Gradle 缓存指向 `~/.ruocun/sandbox/work/<项目根身份>/temp/`，沙箱控制配置位于 `~/.ruocun/sandbox/control/`。

项目 Shell 可以使用工作区、受控缓存、系统运行库、若存使用的 Python 和已识别的 Git for Windows 安装。其他自定义工具链能否启动取决于它所需的文件是否处于这些范围内。

每条命令启动前，若存会按名称遮蔽项目和子项目中已有的 `.env`、`.env.*`、`.npmrc`、`.netrc`、`.pypirc`、`.git-credentials` 和常见凭据目录。扫描会跳过 Git 元数据、虚拟环境、依赖与构建产物等目录，也不识别任意文件里写入的秘密。父进程的普通令牌变量不会传给项目命令。项目的 `.ruocun` 和本次实际采用的用户、项目、管理规则文件由客户端保护。需要更改项目规则时使用 `/permissions`。

普通受管命令限制外网访问。公开资料查询由 WebSearch、WebFetch 处理。FetchLockedWheels 从客户端受信的软件源恢复已有 Python 锁文件指定的 wheel，安装发生在项目环境内。PushBranch 核对公网 HTTPS 远端、目标分支和提交，普通推送遇到远端分歧会停下。连接仅使用已核验的公网地址，并拒绝重定向。

## 将报告直接写入新文件

Windows、Linux 和 macOS 的原生前台 Bash 可通过 `stdoutFile` 把标准输出连到一个新的绝对路径。例如，命令 `python report.py` 负责生成报告，`stdoutFile` 指定已有目录中的 `D:\Reports\result.json`。在 Linux 或 macOS 上填写本机的绝对路径。程序的诊断仍通过标准错误返回。此参数适用于 `shell="native"`。

若原生沙箱拒绝创建目标文件，且若存确认生成器还没有启动，工具结果会给出本次拒绝原因和 `hostRetry` 凭据。保留原参数并附上该凭据即可申请单次宿主执行。审批会说明任务、工作目录、命令和输出文件。Default 交给用户，Auto 审查本次宿主调用，全权放行仍须通过硬性检查，Plan 阻止执行。凭据仅在当前任务内有效，下一条普通命令继续使用原沙箱设置。

脚本已经启动后返回的失败应依据实际诊断处理。程序自报的权限错误、后端不可用和目标文件已存在均不会产生宿主重试凭据。运行中的后台任务和直接写在命令字符串里的重定向沿用原执行路径。

## 需要本地测试服务时

Windows 原生的 cmd、PowerShell 和 Windows 程序使用 MXC。不同系统上，单靠默认的出站拒绝仍可能允许容器内自连。若存为 IPv4 和 IPv6 添加显式拒绝规则，默认禁止同一容器内的程序通过 TCP 回连自己。显式请求私有回环时，若存会在启动前返回能力限制。[微软维护者对容器内回环的说明](https://github.com/microsoft/mxc/issues/1261)和[固定版本的网络规则](https://github.com/microsoft/mxc/blob/v1.1.0/docs/backends/process-container/networking.md)解释了两者的区别。

即使程序不访问外网，Windows 版 Python 也可能在创建 `socket.socketpair()` 或 `asyncio` 事件循环时等待本机连接，直到命令超时。若存会保留沙箱限制。需要这类连接的 Linux 兼容测试可以使用下文的 WSL2 私有回环。

Linux 兼容的测试可以在 Windows 上通过 Bash 的 `shell="linux"` 运行。开启沙箱后，若存以已注册的默认 WSL2 发行版启动 Bubblewrap，为每次调用建立单独的网络命名空间。项目挂载为 `/workspace`，该次批准的额外 Windows 目录按顺序挂载为 `/grants/1`、`/grants/2` 等。需要 TCP 的测试显式传入 `"privateLoopback": true`，并在同一条命令中启动服务和客户端。它们可通过 `127.0.0.1` 通信，宿主和其他调用的监听端口保持隔离。

此模式需要默认以普通用户运行的 WSL2 发行版、`/usr/bin/python3`、`libseccomp.so.2` 和系统安装的 `/usr/bin/bwrap`。Ubuntu 24.04 x64 也可从 `~/.ruocun/dependencies/bubblewrap/ubuntu-24.04-x64/bwrap` 加载若存核对摘要的受管文件，或通过 `RUOCUN_BWRAP_EXEC` 指定该文件。每次调用会丢弃 Linux 内核能力。启动失败时工具会给出原因。

## 能力边界

Hook/MCP/LSP 是已配置的可信扩展，排除在首版保证之外；框架自身配置、记忆、会话及管理操作继续使用各自的受控端口。这是内置文件/命令入口的限制，不是整个若存进程或所有管理功能的系统隔离。

当前验证聚焦 Windows x64 默认 cmd 协议，额外 Python 启动桥保留原 `/d /s /c`、引号、标准句柄和退出码。MXC 内 PowerShell 的语言限制可能影响 .NET 操作。后台接回指宿主未重启且原 runner 仍存活时，不保证跨 Windows 重启继续运行。真实终端视觉与缩放体验单列验收。

MXC 的目录规则和具体行为由原生 ProcessContainer 执行。完整能力及宿主限制见[微软后端说明](https://learn.microsoft.com/en-us/windows/apps/develop/mxc/platform-support)。
