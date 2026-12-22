# 若存桌面版 v3.0.0

[下载 Windows x64 便携包](https://github.com/hmmgotit/RuoCun/releases/download/v3.0.0/RuoCun-Desktop-v3.0.0-win-x64.zip) · [校验、安装与恢复](../docs/install-and-recovery.md)

安装 [Git for Windows](https://gitforwindows.org/) 后完整解压 ZIP。便携包内含 CPython 3.11.9 和 Electron。首次使用请双击 `首次配置.cmd`，选择项目，在中文终端向导中配置账户并确认项目信任。有可用配置时可直接启动。

双击 `若存.exe`，点击「添加项目」并选择目录。桌面版只打开一个实例，再次启动会切回原窗口。需要终端时运行 `若存终端.cmd`。两者共享本机当前用户的账户、配置和历史会话，复制程序目录不会带走这些数据。

一次可运行一个桌面主任务。发送前请核对项目、权限和 Shell 执行位置。模型调用可能产生费用，工具可在授权范围内修改项目。

## 使用

- 侧栏打开已有会话时只预览。点击「接续会话」或在该会话发送消息后才取得执行权。若终端正在使用这段会话，先在终端正常退出再刷新。首次设置账户、项目授信和未决操作恢复仍由终端处理。
- 忙时可以翻历史和写草稿。原任务继续运行，点击运行提示返回。审批仅适用于当次显示的整批动作。停止后保留已写入的文件。
- 模型名前的圆环表示最近一次主模型请求占用的上下文。悬停查看比例和 Token 用量，点击查看当前上下文、会话累计预估费用（人民币）和缓存命中率。费用沿用若存会话账本，实际扣费以服务商账单为准。命中率按有缓存回执的输入 Token 加权。
- 仅翻看历史时隐藏圆环。接续会话后恢复已记账的累计统计，上下文等下一次主模型上报后更新。缺少数据时显示「暂无数据」，只有部分回执可核实时标注「部分」。
- 使用 DeepSeek 配置和 `deepseek-*` 模型时，如果接口返回思考文字，会在回复上方逐步展开。文字结束后点击「已思考」可回看。计时从首段思考文字到回复或工具开始，不含之前的等待时间。只提供公开摘要时显示「分析摘要」。没有可看的内容时只显示耗时。
- 连续命令、文件操作和子代理分别成组。点击组名可看每项状态，再点击具体操作查看当前权限允许的详情。主动说明直接显示，审批仍需单独处理。「已提交」指后台任务已登记，最终结果请查看执行记录。
- 切换会话、刷新页面后仍能回看本次启动期间的进展。每轮保留最近 120 条，过长的内容标明截断。桌面退出后清空进展缓存，不增加思考文字存档。重启后仍可查看原有对话和工具记录。
- 如需沙箱，请先单独安装 [Microsoft MXC 1.1.0](../docs/windows-sandbox.md)。选好项目后，点输入框下方的「Shell · 宿主机」启用该项目的 Windows MXC 沙箱。空项目自检通过后显示「沙箱 · 已启用」，空闲时再点一次可关闭。新项目默认宿主机，选择按项目保存在本机 `%LOCALAPPDATA%\RuoCunDesktop\sandbox.json`，重启后重新自检。运行和等待审批时不能切换。
- 沙箱只控制若存受管 Shell 的执行位置，独立于工具审批。自检失败会阻止发送，点「沙箱 · 不可用」可重新检测或明确关闭沙箱。自检通过后具体命令仍可能受策略限制，若存不会自动改用宿主机。
- 「设置 → 受控学习」默认开启。存在可用依据时，若存可能额外调用模型提炼项目经验。每次启动引擎最多分析 6 次，每次最多提炼 2 条。关闭开关后，下次启动引擎生效。要在当前会话使用新设置，可在任务结束后退出桌面，再重新打开并接续会话。此开关不修改终端的启动偏好。
- 右上角可最小化、最大化或还原窗口。任务进行中关闭窗口，可选「继续任务」或「停止并退出」。
- 用 Ctrl+Shift+G 展开审查。它比较发送时与当前或收尾时的文件内容，会包含编辑器和其他进程同期保存的更改。审查只读，无法还原修改。下一轮会刷新基线，退出后不保留差异。
- 历史预览读取最近一页归档，部分工具内容因权限或截断仅显示说明。对比跳过忽略项和不可读内容，单个 UTF-8 文本最多 256 KiB、5000 行，扫描文本合计最多 48 MiB，返回最多 200 个文件、合计 2 MiB。请留意面板中的范围提示。
- 项目列表、草稿、置顶和收纳记录在本机 `%LOCALAPPDATA%\RuoCunDesktop`。聊天和工具执行仍按若存原有规则持久化。显示未能确认停止时，保留现场并在终端核实，避免重复运行命令。

## 从源码启动

使用 [v3.0.0 标签源码](https://github.com/hmmgotit/RuoCun/tree/v3.0.0)，准备 Git for Windows、Node.js 和 npm。按[独立终端安装步骤](../docs/install-and-recovery.md#独立安装终端版)准备安装了同版若存的 CPython 3.11 环境。进入源码根目录，在同一个 PowerShell 窗口中运行以下命令。若使用其他虚拟环境，请将第一行改成实际的解释器绝对路径。

```powershell
$env:RUOCUN_PYTHON = Join-Path $env:LOCALAPPDATA 'RuoCun/venv-3.0.0/Scripts/python.exe'
Set-Location -LiteralPath .\desktop
npm ci
npm run check
npm run build
npm start
```

渲染代码修改后重新运行 `npm run build`。也可在设置好解释器的环境里运行[启动若存桌面.cmd](启动若存桌面.cmd)。需要指定项目时用 `npm start -- --project "C:\path\to\project"`。

## 从源码构建便携包

在 Windows x64 上使用 CPython 3.11.9 和 Node.js 22.12 以上版本。先完成上面的 `npm ci` 和 `npm run build`，再返回仓库根目录。用已经通过安装验证的本版 wheel 所在目录作为 `--dist`。使用全新的输出目录，目录名尽量简短。

准备独立的构建目录，以下用 `D:\rc-build` 举例。把 [CPython 嵌入版](https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip) 和 [Electron Windows x64](https://github.com/electron/electron/releases/download/v45.8.2/electron-v45.8.2-win32-x64.zip) 两个原始 ZIP 以原名保存到该目录。打包脚本会核对两个 ZIP、pip wheel 和锁定的依赖。

```powershell
$assets = 'D:\rc-build'
py -3.11 -m pip download --only-binary=:all: --require-hashes -r requirements-runtime-win311.lock -d "$assets\wheels"
py -3.11 -m pip download --only-binary=:all: --no-deps pip==25.3 -d $assets
py -3.11 -I -X utf8 desktop\package_windows.py --assets $assets --dist .\dist --output "$assets\out"
```

生成的 ZIP 在 `dist` 下。将其解压到另一目录，把环境变量 `RUOCUN_QA_DESKTOP_EXE` 指向解压后的 `若存.exe`，再运行下方窗口验证。便携版只加载随包的运行时。开发模式可通过 `RUOCUN_PYTHON` 指定独立环境。

## 已知边界

- 对于历史会话中经钩子改写、涉及其他工作树、缺少执行依据或当前禁止读取的工具内容，桌面会隐藏无法核实的部分。无法核实执行位置的审批请回到终端处理。
- 如有执行器状态未确认，桌面会保留现场。选择保留未决记录并退出前需要等待所有执行器空闲，这可能包括之前启动的独立任务。
- Windows 受管记录路径已按完整文件名处理。第三方工具仍可能限制其输入路径长度。
- 桌面优先使用显式设置的 `RUOCUN_MXC_EXEC`。未设置时会先复用已有的 `%USERPROFILE%\Apps\RuoCun\dependencies\mxc\1.1.0\bin\x64\wxc-exec.exe`，否则使用用户目录下的 `.ruocun\dependencies`。如有多份安装，建议明确指定希望使用的执行器路径。

## 源码验证

使用相同隔离环境运行 `npm run qa -- --timeline` 核对思考折叠与会话切换，`--groups` 核对命令结果和子代理，`--usage` 核对上下文、会话费用与缓存统计，`--sandbox` 核对实际执行位置和故障处理。Windows 沙箱用例需将 `RUOCUN_MXC_EXEC` 指向配套的 MXC 1.1.0 执行器。

在白名单测试环境从 `desktop` 执行 `npm run qa` 及 `npm run qa -- --review`，测试解释器用 `RUOCUN_PYTHON` 指定。仅在本机临时配置与项目中使用可控的模型回复，窗口、Deck、历史、执行器和文件操作均为实际实现。测试会短暂打开真实窗口。合成用户目录位于本目录下忽略的 `.test`，不应提交该目录。另可使用 `--long-path`、`--learning`、`--feedback` 分别复测长路径、学习开关、进展回看。`npm run qa -- --window` 会实际移动鼠标，在测试窗口内点击标题栏，运行期间应让鼠标保持空闲。
