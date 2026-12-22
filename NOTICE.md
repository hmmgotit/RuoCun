# 若存 Code 发布须知

若存提供 Windows 桌面应用与 Python 终端入口，可在本机编辑代码、执行命令、审批操作和恢复会话。

v3.0.0 桌面便携包内含 CPython 3.11.9 和 Electron，使用 React、React DOM 和 Lucide。随附运行时和组件保留各自的许可。Git for Windows 和可选的 Microsoft MXC 1.1.0 需另行安装。

桌面用户首次可运行 `首次配置.cmd`，然后用 `若存.exe` 启动。终端用户可运行 `若存终端.cmd` 或已安装的 `ruocun` 命令，用 `/help` 查看命令，用 `/doctor` 检查运行环境。

若存原创内容采用 [MIT 许可证](LICENSE)。随附组件的许可见 [第三方许可证](THIRD-PARTY-LICENSES.txt)。

上下文压缩参考 DeepSeek Harness 固定提交 `e8f7b93a344964de3dca1ace9e72b6e4d6de87cb`（MIT，Copyright 2026 DeepSeek）。参考内容包括 `compaction-basic` 的完整请求预算、近期原文保留、工具结果头尾裁剪、旧摘要重整，以及原文与模型投影的区分。[参考源码](https://github.com/deepseek-ai/deepseek-harness/tree/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb)

若存保留压缩失败时停止的策略，并使用现有 SQLite 事务、执行范围和权限体系保存原文归档。

## InsightMem 历史原文检索

历史原文检索迁入 InsightMem 固定提交 `b34b7c00f1994ea042b83bee318d2a1b33f6cdec` 的源码。InsightMem 原创贡献按其 MIT 许可使用，原许可文本和 InvMem 来源声明随包保留。InsightMem 的 MIT 许可范围以其许可和来源声明为准。迁移按用户已获得上游源码使用授权的说明执行。[固定源码](https://github.com/Kline-song/InsightMem/tree/b34b7c00f1994ea042b83bee318d2a1b33f6cdec) · [InsightMem 的来源声明](https://github.com/Kline-song/InsightMem/blob/b34b7c00f1994ea042b83bee318d2a1b33f6cdec/NOTICE.md)

| 上游文件 | 迁入内容与适配 |
| --- | --- |
| `text.py`、`coding/parse.py` | 复用词法分词、串联标识符拆分、带重叠的 Unicode 片段切分。若存为源记录分配稳定身份，并用二分查找定位切片边界。 |
| `coding/config.py`、`coding/lexical.py`、`coding/service.py` | 复用切片和检索的默认限值、两路 BM25、余弦排序和倒数排名融合。若存用标准库模拟词法得分的 float32 累加并计算向量相似度。词法在获准的 SQLite 原文快照上即时计算。上游用添加请求和消息编号构造平分时使用的稳定 ID，若存改用工作区、会话和原文位置。 |
| `coding/filter.py`、`coding/evidence.py`、`coding/selection.py`、`coding/content.py` | 复用整条助手过程叙述过滤、同源相邻片段组装、原文范围去重和证据选择。若存按归档角色分类，链接定位到原文字符范围，并在返回前复核权限、撤回和替代状态。 |
