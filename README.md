# WorkBuddy × Claude Code

把 WorkBuddy 主聊天框接到本机的 Claude Code。WorkBuddy 负责输入和显示，Claude Code 负责回答、执行工具和管理会话，桥接只在两者之间传递消息、卡片和选择。

- **`/cc-` 开头的是 Claude Code 的命令，`/wb` 开头的是桥接自己的命令。** 其他文字原样发给 Claude Code。
- Claude Code 的回答、错误和确认请求原样显示，你的选择原样交回。模型、权限、技能、插件和 MCP 都在 Claude Code 里设置。

| 系统 | 安装包 | 说明 |
| --- | --- | --- |
| Windows 10 / 11 x64 | [Windows 95 待实机验收包](packages/WorkBuddy-ClaudeCode-Windows-x64-95.zip) | [安装、诊断与卸载](windows/先读我.txt) |
| macOS | [macOS 89 试用包](packages/WorkBuddy-18468-终端测试版.zip) | [使用说明](macos/使用说明.md) |

需要 Claude Code 2.1.278 或更高版本。Windows 版在安装和启动时核对，过旧时提示运行 `claude update`。安装包不含模型、登录凭据或会话记录，可用 [SHA256SUMS](packages/SHA256SUMS) 核对。

## 命令

输入 `/cc-` 从菜单选择，可以接着写参数，也可以直接发送「/名称 参数」。菜单取自本机 Claude Code，自动更新。Claude Code 不支持某条命令时，会显示它自己的回复。

下面五条在这种连接方式下不由 Claude Code 声明，只能通过它的控制接口或启动参数使用，因此由桥接加入菜单并代为调用。

| 命令 | 作用 |
| --- | --- |
| `/cc-rewind [轮次]` | 回到某一轮之前，恢复文件和对话，或只恢复其中一项。终端里进行的轮次也可以选 |
| `/cc-resume [会话编号]` | 从当前文件夹的历史会话中选一个继续，包括终端里的会话 |
| `/cc-branch [名称]` | 把当前对话复制一份，在副本中继续。原会话保留，用 `/cc-resume` 返回 |
| `/cc-btw 问题` | 旁问一句。Claude Code 根据当前对话回答，不打断正在运行的任务，也不写进对话 |
| `/cc-plan [任务]` | 进入计划模式，计划完成后由你在卡片中确认 |

常用的还有 `/model` 切换模型、`/compact` 压缩上下文、`/clear` 清空上下文、`/context` 查看占用和 `/usage` 查看用量。

单独发送「/wb」列出桥接的全部命令。常用的有以下几条。

| 命令 | 作用 |
| --- | --- |
| `/wb 桥接状态` | 核对版本、工作目录、会话、模型和权限模式 |
| `/wb 接回任务` | 断线、重启或停止后，取回没有显示的回答和卡片 |
| `/wb 停止任务` | 中断当前一轮，与 WorkBuddy 的停止按钮相同 |
| `/wb 任务进度`、`/wb 工具详情` | 查看进行中的任务，或最近一轮的工具调用 |
| `/wb 追加指令 要求`、`/wb 即时追加 要求` | 本轮成功后再发，或立即交给正在运行的 Claude Code |
| `/wb 实时对话 要求` | 生成期间可以在输入框继续补充 |
| `/wb 后台任务 要求` | 转到后台运行，用 `/wb 接回任务` 取回 |

桥接命令要从消息的第一个字符开始写。不加 `/wb` 的中文是普通聊天。

## 工作目录和权限

每个任务使用 WorkBuddy 为它选择的本地文件夹，效果与在该文件夹中打开终端运行 `claude` 相同。没有选择文件夹时使用任务自己的目录。换文件夹请新建任务。

桥接没有自己的权限设置。Claude Code 需要确认时，WorkBuddy 显示审批卡，内容是请求的原文，因此可能包含密码等信息并留在聊天记录中。Claude Code 提供「不再询问」时，卡片会多一个按钮并写明范围，规则由 Claude Code 保存。在 Claude Code 里把默认模式设为跳过确认，这里同样不询问。

Windows 版的 Claude Code 使用你自己的设置，并继承桥接启动时的全部环境变量。改动环境变量后请重新启动桥接。macOS 测试版使用隔离配置和本机模型。

> **打开来历不明的代码前请先检查。** 终端里的 `claude` 第一次进入文件夹时会询问是否信任它，桥接所用的连接方式没有这一步。文件夹自带的 hooks 和 `.mcp.json` 服务在任务开始时就会运行。

桥接只接受带连接密钥的本机请求，并核对请求来自已签名的 WorkBuddy 和当前任务。核对不通过时只能对话，不提供文件和工具。

## 在 Windows 上开始

1. 完整解压，用普通用户双击 `01-Setup.cmd`。安装器检查 Python、Git for Windows 和 Claude Code。
2. 面板显示「就绪」后，在 WorkBuddy 的模型设置中添加自定义模型，打开工具调用。

   | 设置 | 填写内容 |
   | --- | --- |
   | 协议 | OpenAI 兼容 Chat Completions |
   | 接口地址 | `http://127.0.0.1:18468/v1/chat/completions` |
   | 只要求 Base URL 时 | `http://127.0.0.1:18468/v1` |
   | 模型 ID | `claude-code` |
   | API Key | 面板上的「连接密钥」 |

3. 新建任务，选中 `claude-code`，用「选择分组」→「选择本地文件夹」选好文件夹，直接开始对话。发送「/wb 桥接状态」可核对版本 `WB-LIVE-95-WIN` 和目录。

`claude-code` 只是 WorkBuddy 连接桥接的名称，实际模型由 Claude Code 决定。日常启动、诊断、升级、回退和卸载见[先读我](windows/先读我.txt)。

### 升级

- 等任务和审批结束，从新解压的目录运行 `01-Setup.cmd`，按提示退出旧面板。连接密钥、地址和模型 ID 不变，原来的任务可以继续。
- 从 92 或更早版本升级时，不再需要授权项目，也没有「仅对话」「只读」模式。以前选过这两种模式的任务，现在按 Claude Code 自己的权限设置运行。「仅对话」任务已有的会话仍在任务自己的目录中。
- 93 版起去掉了代替 Claude Code 做事的 `/wb` 命令。历史、分叉和旁支改用上面的 `/cc-` 命令。模型、用量、上下文、配置、技能和扩展用 Claude Code 自己的命令和设置。文件直接在 WorkBuddy 中添加，或写 @ 路径。
- 在本版中用过的任务可以回退到 93 版继续，不能回退到 92 或更早版本。回退到更早版本后新建任务，用 `/cc-resume` 找回会话。

### 思考块报错

`API Error: Content block is not a thinking block` 表示模型服务返回的流式内容编号与类型不符，不代表登录失效。用同一 Windows 账号在终端运行 `claude` 对比。如果同样出错，请检查模型服务或兼容网关。桥接原样传递 `CLAUDE_CODE_DISABLE_THINKING` 等环境变量，不修补上游数据。详见[记录](docs/2026-12-25-windows-thinking-block.md)。

## 在 macOS 上测试

macOS 版用于在本机 Qwen2.5 上试运行。准备好 Python 3、Claude Code、Ollama 和模型后运行以下命令。从 86 或更早版本升级需要完整重启常驻入口，旧入口会拒绝热加载新引擎。

```sh
./outputs/workbuddy-18468.command --check
./outputs/workbuddy-18468.command
```

接口地址和模型 ID 与 Windows 相同，API Key 是 `wb-local`。详见[使用说明](macos/使用说明.md)。

## 行为约定

| 文档 | 内容 |
| --- | --- |
| [命令和会话](docs/branches.md) | 命令菜单、恢复、分支、旁问和并行任务 |
| [消息送达与恢复](docs/delivery.md) | 防重、停止、断线、重启和接回 |
| [运行状态与后台通知](docs/activity.md) | 折叠区、工具进度、错误和后台回复 |
| [卡片、追加与答题](docs/interaction.md) | 审批、问卷、草稿和追加队列 |
| [实现与验收](docs/architecture.md) | 模块、构建、打包和交付要求 |

`docs/` 中带日期的文件是各版本的验收记录，内容只对应当时的版本。

## 验证范围

本版在隔离环境中用真实 Claude Code 2.1.318 和 2.1.278、本机模拟模型接口验证，从 Windows 安装包启动引擎，覆盖文件夹、项目设置与 hooks、用户级 MCP、文件和图片、审批、计划模式、回退、分支、旁问和恢复。两个平台的回归测试另用模拟请求运行。

**尚未在 WorkBuddy 界面和 Windows 实机上复验本版。** 安装、托盘、进程签名核对、卡片和折叠显示以目标电脑上的结果为准。
