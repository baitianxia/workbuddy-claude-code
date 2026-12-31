# Windows 思考块错误排查记录

2026-12-25，WorkBuddy × Claude Code。现场有一轮对话失败。用户此前报告 Windows CLI 版本为 2.1.77，本轮使用的桥接版本、CLI 版本、主模型、子代理模型和服务端均未独立核实。未采集账号配置、用户聊天文件或原始网络流。

## 现场事实和判断边界

进入计划模式成功，之后两个 Agent 工具分别约 52.6 秒、79.8 秒后报告未完成，两个后台任务均失败。最后显示 `API Error: Content block is not a thinking block` 和一条核对工具结果及登录状态的中文提示。没有证据证明登录失效、到达桥接超时或两个子代理均因同一故障退出。

旧版 Windows 49 的原生驱动对失败结果统一追加这条中文提示。检查 67 包未找到同句提示。仅凭这条文案无法确定现场版本。67 另有三个经验证的问题，分别是遗漏两个显式思考设置、合成错误和最终结果的展示与过滤不一致、收到失败终态即释放仍可用的进程。

根据 [Anthropic 流式协议](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/blocks#streaming)，增量事件要对应同一编号的内容块。向文本或工具块发送思考增量或签名，可在真实 Claude Code 中触发同一解析错误。原生模式下，模型服务的响应先由 CLI 解析，桥接随后读取 CLI 输出的事件。现场究竟是服务、兼容网关还是 CLI 的处理造成不匹配，仍待核实。

## 复现与验收

Windows 68 引擎在 macOS 上使用临时用户目录、本机回环模拟接口和真实 CLI 测试。测试不连接用户的 Windows 电脑或真实模型服务。

1. 运行 `python3 -B -m unittest discover -s tests -p test_windows_api_failure.py`，回放一次计划模式、两次子代理失败和主会话结果。验证成功和失败均以主会话回执为准，原始错误只显示一次，不泄露嵌套错误、请求头或推理。验证设置透传、失败后复用、配置变化及重置失败时的隔离。
2. 将指定版本的 CLI 放在 PATH 首位，运行 `python3 -B tests/windows_cli_smoke.py`，再加 `--env-settings` 重复。模拟服务先正常结束一个思考块，再把思考增量发到下一文本块。下表是本次观测，CLI 自行选择恢复方式。

| Claude Code | 模拟服务收到的请求 | 桥接回执 | 同一进程下一轮 |
| --- | --- | --- | --- |
| 2.1.77 | 流式，再转非流式 | 保留 CLI 返回的成功结果 | 四题问卷通过 |
| 2.1.278 | 一次流式 | 失败，原始错误显示一次 | 四题问卷通过 |

另在 2.1.77 的非流式请求返回 HTTP 400 时，桥接只显示一次过滤后的服务错误。两个版本分别验证了旁支切换、原生清空回执和不同工作目录的并行会话。

运行 `python3 -B tools/sync_core.py --check`、`python3 -B tools/package_windows.py` 和 `python3 -B -m unittest discover -s tests -v`。共 322 项，318 项通过，4 项因需要 Windows 原生事件、Windows CPython 离线依赖、TCP 进程归属或 PowerShell 跳过。未运行目标 Windows 桌面、安装升级或远程 CI 验收。

## 本地试用包

本次针对 Windows 的修改基于现有工作区 67 版，Git 基线为 `6de0c14`，未发布。构建产物为 `WorkBuddy-ClaudeCode-Windows-x64-68.zip`，SHA-256 为 `0ca05097346c81f3329e6b074b9679e82f741b397a167a45dec0b73f33e3a55c`。已核对压缩包、21 个清单文件、4 个离线依赖及许可证。中文使用说明保留 UTF-8 BOM 和 CRLF。无需清空会话或修改模型设置。升级步骤见 [Windows 使用说明](../windows/先读我.txt)。

现场对比时，在同一 Windows 用户和相同服务配置下，分别从独立空目录的直接 CLI 和 WorkBuddy 测试普通问答与只读子代理。记录版本、模型名、是否复现和失败阶段即可。若直接 CLI 也复现，优先核对服务侧事件编号、块类型和增量类型。不要分享密钥、会话文件、推理、签名或请求正文。
