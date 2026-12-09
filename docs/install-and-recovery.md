# 安装与恢复

在 Windows x64 安装 CPython 3.11，打开 PowerShell 或 Windows Terminal。下载 wheel，把下面的路径换成实际下载位置。[v2.6.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.6.0)

```powershell
$venvPath = Join-Path $env:LOCALAPPDATA 'RuoCun/venv-2.6.0'
py -3.11 -m venv $venvPath
$ruocunPython = Join-Path $venvPath 'Scripts/python.exe'
$wheel = '.\ruocun-2.6.0-py311-none-win_amd64.whl'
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

在终端或桌面启动的会话中，可用 `/sandbox on`、`/sandbox off` 切换执行位置，用 `/sandbox` 查看状态。权限模式由 `/mode` 单独选择。

离线安装需要若存 wheel 和 Python 依赖。目标机器要在沙箱中运行 Windows 原生 Shell 时，一起带上独立的 MXC 执行器。先在 Windows x64 的 Python 3.11 环境里下载 `requirements-runtime-win311.lock` 对应的依赖，再从本地安装。

```powershell
py -3.11 -m pip download --only-binary=:all: --require-hashes -r requirements-runtime-win311.lock --dest wheelhouse
# 复制 wheelhouse、锁文件和若存 wheel 后，在目标机器运行
& $ruocunPython -I -X utf8 -m pip install --no-index --find-links wheelhouse --require-hashes -r requirements-runtime-win311.lock
& $ruocunPython -I -X utf8 -m pip install --no-index --no-deps $wheel
```

## 继续会话

若存把会话与配置存在用户目录下的 `.ruocun`。回到同一个项目，用 `--continue` 继续最近的未完成会话，或加上会话 ID 打开指定历史记录。也可以在交互界面用 `/resume` 选择会话。运行 `/recovery` 可查看需要核对的未决操作。

恢复会话时可以继续查看历史对话和留存的工具结果。新启动的受管命令遵循当前会话的沙箱开关。恢复后可以用 `/sandbox` 核对执行位置。

若存会优先核验 Windows 原生受管 Shell 的原始回执，也会核对有恢复记录的内置 `Write` 和 `Edit`。如果文件已达到预期内容，若存会保存这次核验的结论。如果文件发生冲突，提示会列出已有证据，并给出接受现状或保留未决记录的选项。

重新打开原会话时，每个中断回合最多自动接续一次。账户与权限仍匹配、回合未取消时，若存先查证原工具结果。证据齐备后，从下一步按正常权限继续。

对于有合并材料的单处 `Edit`，如果预期改动可以精确定位并保留你在同一文件中的其它改动，若存会在支持文件事务的 Windows 本地文件系统上自动合并，然后续跑。两边对同一处有不同改法，或无法保护写回时的文件版本，若存会只读核验，给出差异、候选和卡点。系统核验通过后才恢复正常权限。

如果核验仍无法确认，若存会保存已有结果和阻塞原因。结果不明的写操作保持未决，之后打开同一会话也不会再次自动接续。可用 `ruocun --continue <会话 ID> /recovery` 查看已保存的核验说明、冲突证据和可选处置。

```powershell
& $ruocunPython -I -X utf8 -m ruocun --cwd 'C:\path\to\project' --continue
```

## 更新和回退

1. 先用 `/tasks` 查看后台任务，等待完成或停止后用 `/exit` 退出。
2. 备份用户目录下的 `.ruocun` 整个目录，包括会话数据库及其伴随文件。保留项目内的 `.ruocun/memory`。若另用 `--config` 指定配置文件，也一起备份。跨 Windows 用户恢复时，通过向导重新录入系统凭据。
3. 在新的虚拟环境安装新包并运行 `pip check`。保留旧环境和旧数据备份。
4. 需要回退时，退出相关程序，用旧虚拟环境配合同版本的数据备份重新启动。遇到旧会话格式迁移提示，先读 `--help` 中 `--upgrade-session` 的用法。[v2.3.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.3.0) · [v2.2.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.2.0) · [v2.1.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.1.0) · [v2.0.0 下载](https://github.com/hmmgotit/RuoCun/releases/tag/v2.0.0)

从 v2.2.0 升级后，原有 Markdown 记忆继续加载。在要积累工程经验的项目中运行 `/memory project enable`。如需从旧会话提取经验，可选定会话或时间范围补录。[工程记忆用法](memory-design.md)

卸载时，对安装若存的虚拟环境运行 `python -m pip uninstall ruocun`。写入范围和审批规则见 [Windows MXC 沙箱](windows-sandbox.md)。
