# 首次部署 / 改设置

所有设置在首次部署时一次完成，写进配置文件（默认 `~/.config/agent-bridge/config.json`）。之后运行时只读配置。要改设置，再跑一次 setup（加 `--force`）。

## 由 agent 代为部署（用户不在终端里时）

0. 新设备先按仓库里的 `INSTALL.md` 检查工具（`./install.sh --check`）；缺的先问用户是否安装，登录和 API key 由用户本人完成。
1. 探测环境：`agent-bridge setup --detect`（加 `--no-models` 跳过模型发现，更快）。输出里有本机找到的 agent、路径、Codex 可选模型和推理强度、pandoc 路径。
2. 用一次提问把下面几项问清楚（给出探测到的默认值）：
   - **数据目录**：存放 agent 之间的全部通信记录（请求、回复、附件副本）。必须问，不能替用户选；首次部署不传 `--data-dir` 会报 `data_dir_required`。告诉用户：默认 `~/.agent-bridge` 以点开头，在 Finder 里是隐藏的；想方便查看可以放在 `~/Documents/agent-bridge-data` 这类位置
   - 主窗口 agent：`claude`、`codex`，可以都选（两边都能发起派发）
   - 执行方 agent：`codex`、`claude`，`deepseek`（DeepSeek 官方 harness，自动用 dsh adapter）。`setup --detect` 的 `worker_aliases` 列出这类别名
   - 有多个主窗口时，每个主窗口的默认执行方（例如 claude→codex、codex→claude）。不能是它自己
   - 每个执行方的默认模型和推理强度
   - 每个执行方的分工说明（用户自己写，可留空；不要替用户编）
   - 附件副本清理方式：`manual`（用户要求时才清理）或 `auto`（再问保留几天）
   - 默认超时（默认 20 分钟）
3. 写进配置：

```
agent-bridge setup --non-interactive [--force] \
  --data-dir <目录> --main-agents claude,codex --workers codex,claude \
  --default-worker codex --default-worker-by-host codex=claude \
  --model codex=<模型> --effort codex=<强度> --role "codex=<分工>" \
  --cleanup manual|auto [--keep-days 30] --timeout-minutes 20
```

`--force` 时没列出的已有执行方会保留，列出的执行方沿用已有的路径、模型、强度和分工，只改参数里明确给出的项。

DeepSeek（dsh）：需要 DeepSeek Harness ≥ 0.2.2，并把 `DEEPSEEK_API_KEY=<key>` 写进 `~/.dsh/.env`（`chmod 600`；headless 不读桌面版的登录，key 由用户本人填写）。模型不写就用 dsh 的默认（`deepseek-flash`），写法 `--model deepseek=<模型>` 或 `--model deepseek=<provider>/<模型>`。

配置里还有 0.6.1 移除的 OpenCode 执行方（adapter 是 `opencode`）时，`doctor` 和 `setup --force` 会报出来。问过用户后二选一，都是一条命令：

- **删掉**（常见名字 `deepseek-oc`）：`setup --non-interactive --force --remove-worker deepseek-oc`。它是全局默认执行方时，同一条命令里加 `--default-worker <配置里另一个执行方>`；按主窗口的默认执行方指向它时，自动退回全局默认。配置里只有它一个执行方时不能只删，用下面的改绑。
- **保留名字、改绑到 dsh**：`setup --non-interactive --force --workers <原执行方名> --adapter <原执行方名>=dsh --bin <原执行方名>=<dsh 路径>`，三处写同一个名字（例如 `deepseek-oc` 就三处都写 `deepseek-oc`，`deepseek` 就都写 `deepseek`）。默认执行方的设置不用动；这个执行方以前的 OpenCode 会话续接不了（`find` 里标为不可续接），新话题照常。

Claude 执行方：`--model claude=<模型或别名> --effort claude=<强度>`，不写就用 Claude 自己的默认。

可选：`--bin codex=<路径>`（探测不到时）、`--adapter <名字>=<adapter>`（自定义名字）、`--pandoc <路径>`、`--recent-hours 12`（同项目最近有别的对话时先问用户；0 关闭）。

4. 跑 `agent-bridge doctor`，把结果告诉用户，**写明数据目录的完整路径**和怎么打开（`open <数据目录>`）。`doctor` 的 `workers` 按执行方列出：实际启动的 agent、每个任务的隔离机制（`sandbox` / `tool_permissions`，是静态机制，不代表当前环境已验证）、版本状态（`ok` / `unverified-allowed` / `unverified-blocked` / `probe_failed`）、沙箱预检结果、当前可用的任务。

## 用户在终端里

`install.sh` 会自动进入交互式 setup；也可以单独运行 `agent-bridge setup`。

## 换位置部署

- 配置文件位置：环境变量 `AGENT_BRIDGE_CONFIG`。
- 数据目录：`--data-dir` > `AGENT_BRIDGE_HOME` > 配置里的 `data_dir` > `~/.agent-bridge`。
- skill 安装位置：`install.sh --skills-dir <目录> --link-to <宿主的 skills 目录>`。

## 改数据目录

`setup --force --data-dir <新目录>` 只改配置，**不会搬已有记录**。要保留记录：先确认没有运行中的 run（`list` 里没有 running），把旧目录整个移到新位置，再把各 `runs/*/meta.json` 里 `attachments[].copy` 的旧路径前缀换成新路径，最后 `doctor` 和 `list` 验证。
