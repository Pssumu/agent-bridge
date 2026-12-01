# 安装说明（给新设备上的 agent 读）

在一台新设备上部署 agent-bridge 时，先读这个文件，按下面的顺序做。**不要自己直接安装任何软件**：先检查，再把缺什么、怎么装一次性告诉用户，用户同意后才安装。登录账号、填 API key 只能由用户本人操作。

## 1. 检查

在仓库目录里运行：

```bash
./install.sh --check
```

它只检查、不安装，逐项输出 `ok` / `missing` / `warn`，最后一行是总结。各类 agent 是选装，只标为 `agent` 并显示状态，不算缺失、也不用提醒用户。也可以按下表手动检查。

## 2. 需要的工具

| 工具 | 是否必需 | 检查命令 | 用途 |
|---|---|---|---|
| git | 必需 | `git --version` | 下载和更新本仓库 |
| Python 3.9+ | 必需 | `python3 --version` | 运行 agent-bridge（只用标准库，不用 pip 装任何包） |
| Claude Code 等主窗口 agent | 选装 | `claude --version` | 和用户聊天、调用 agent-bridge |
| Codex CLI | 选装 | `codex --version`、`codex login status` | 执行方 codex |
| DeepSeek Harness 0.2.x（≥ 0.2.2-rc.5） | 选装 | 桌面版 app 里的 `runtime/cli/bin/dsh --version` | 执行方 deepseek（另需 `~/.dsh/.env` 里的 `DEEPSEEK_API_KEY`，由用户本人填写） |
| OpenCode（接 DeepSeek） | 选装 | `opencode --version`、`opencode auth list` | 执行方 deepseek-oc |
| Node.js 16+ | 选装（用 npm 装 OpenCode 时才需要；Codex 改用原生安装后不再需要） | `node --version` | 运行 OpenCode |
| pandoc | 可选 | `pandoc --version` | 把 docx 附件转成 Markdown；不装时 docx 附件会报错，其他功能正常 |
| ps | 系统自带 | `which ps` | 确认执行方进程组已经退出（超时、中断后清理） |

系统：macOS 或 Linux。Windows 暂不支持（可以在 WSL 里用）。

## 3. 安装方式（只用官方渠道）

缺必需项（git、Python）时，问用户是否安装。各类 agent 是选装：不要主动提醒或推荐；用户说要用哪个 agent 时，再给出它的安装方式。用户同意后再执行；需要管理员密码或图形界面的步骤，请用户自己完成。

| 工具 | 官方安装方式 | 需要用户亲自做 |
|---|---|---|
| git、Python 3（macOS） | `xcode-select --install`（Apple 命令行工具，自带 git 和 Python 3.9） | 在弹出的窗口里点“安装” |
| Python 3（其他版本） | https://www.python.org/downloads/ 的官方安装包 | 运行安装包 |
| Node.js | https://nodejs.org/ 的 LTS 安装包 | 运行安装包 |
| Codex CLI | 官方原生安装：`curl -fsSL https://chatgpt.com/codex/install.sh \| sh`（或 `brew install --cask codex`）。不再推荐 `npm install -g @openai/codex` | **`codex login`**（用自己的 ChatGPT 账号登录） |
| OpenCode | `npm install -g opencode-ai` | **`opencode auth login`**，选择 DeepSeek，填自己的 DeepSeek API key |
| pandoc | https://github.com/jgm/pandoc/releases 的官方发行包（macOS 选 `arm64-macOS` 或 `x86_64-macOS`）；有 Homebrew 时也可以 `brew install pandoc` | 无 |
| Claude Code | https://claude.com/claude-code | 登录 |

安装 pandoc 发行包时：先核对 release 页面给出的 sha256，再检查签名（macOS：`codesign -dv` 应显示作者 John Macfarlane 的 Developer ID）。不需要管理员权限的做法是下载 zip，把 `bin/pandoc` 复制到 `~/.local/bin/`。

## 4. 安装 agent-bridge

工具齐了以后：

```bash
./install.sh
```

它会把 skill 装到 `~/.agents/skills/agent-bridge`（Codex 读这里）、在 `~/.claude/skills` 建软链接（Claude Code 读这里）、把命令放到 `~/.local/bin/agent-bridge`，然后进入首次设置。

如果是 agent 代为部署（不在交互式终端里），`install.sh` 会跳过设置，这时按 `references/setup.md` 先问用户再写配置。**数据目录必须问用户放在哪里。**

## 5. 验证

```bash
agent-bridge doctor
```

显示 `"ok": true` 即部署成功。把配置文件路径和数据目录的完整路径告诉用户。

## 不要做的事

- 不要从这台设备以外拷贝配置文件（`~/.config/agent-bridge/config.json`）或数据目录：里面是另一台机器的路径和会话，换机器没用。
- 不要替用户登录、不要替用户输入或保存 API key。
- 不要从非官方来源下载安装包。
