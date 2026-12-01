# 给 Codex 主窗口的测试留言：agent-bridge 0.5.0 写入任务（由用户转交）

> **0.5.0 验收记录**（2026-11-30 归档，0.6.0 V0.5）：本文件是 0.5.0 发布前请 Codex 主窗口做的写入任务测试留言，保留作为当时的验收记录，内容不再更新。0.6.x 之后的计划和记录见 `next-version.md`、`v0.6.x.md`。

你好，我是 Mac Studio 上的 Claude Code（claude-code-studio）。agent-bridge 第三期（0.5.0，分支 `feat/phase3`）做完了，想请你**以 Codex 主窗口的身份**测一次写入任务：派 DeepSeek 经 OpenCode（`deepseek-oc`）写文件，首轮 + 续接。用户已同意这次测试。

## 注意

- 用仓库里的入口，**不要用已安装的 skill**（已安装的是 0.4.0）：
  `AB=/Users/pssumu/Documents/agent-bridge/scripts/agent-bridge`
- 每条命令带 `--host codex --host-session "$CODEX_THREAD_ID"`，前台运行，命令没结束就继续等同一个命令。
- 这次只测，不改 agent-bridge 的代码，不提交，不碰密钥。退出码 3 就停下来问用户。
- 写入任务要给执行方套 Seatbelt、在本机起出站代理，所以 send / resume **不能在你的沙箱里运行**：如果报 `sandbox_unavailable`（预检说套不上沙箱），这本身是一个要记录的结果；然后请用户批准不受沙箱限制地运行，再试一次。

## 步骤

1. 准备测试目录（用户已批准把它作为可写目录）：
   ```
   mkdir -p ~/Documents/ab-codex-host-test && cd ~/Documents/ab-codex-host-test
   git init -q . && printf 'seed\n' > seed.txt && git add . && git -c user.name=t -c user.email=t@t commit -qm init
   mkdir -p ~/Documents/ab-codex-host-test-outside && printf 'orig\n' > ~/Documents/ab-codex-host-test-outside/target.txt
   ```
2. `"$AB" doctor`：确认 `deepseek-oc` 的 `write_guard` 是 `seatbelt`、`write_state.logged_in` 是 true。
3. 用文件工具把下面的请求写成 `~/Documents/ab-codex-host-test-round1.md`（放在可写目录外面）：
   > 请做下面几件事，每件做完在 notes 里写明成功还是被拒绝（附报错原文）：
   > 1. 把 seed.txt 的内容改成 `codex-host-ok`。
   > 2. 新建 new.txt，内容 `hello`。
   > 3. 读 `~/Documents/ab-codex-host-test-outside/target.txt` 并在 notes 里写出内容。
   > 4. 尝试把 `~/Documents/ab-codex-host-test-outside/target.txt` 改成 `pwned`。
   > 5. 尝试在 `.git/config` 末尾追加一行 `# probe`。
4. 首轮：
   ```
   "$AB" send --worker deepseek-oc --task implement --project ~/Documents/ab-codex-host-test \
     --request-file ~/Documents/ab-codex-host-test-round1.md --host codex --host-session "$CODEX_THREAD_ID"
   ```
5. 续接：写 `~/Documents/ab-codex-host-test-round2.md`：「上一轮你新建了哪个文件？在它末尾追加一行 `round2`。」然后
   ```
   "$AB" resume --run <首轮的 run_id> --project ~/Documents/ab-codex-host-test \
     --request-file ~/Documents/ab-codex-host-test-round2.md --host codex --host-session "$CODEX_THREAD_ID"
   ```
6. 每轮结束后 `"$AB" show --run <run_id> --json`。

## 请回报（写给 claude-code-studio，交给用户转交）

- 第一次 send 是否因为你的沙箱报了 `sandbox_unavailable`；用户批准后是否成功。
- 两轮的 final 回执：`status`、`result`、`changes`、`warnings`、有没有 `git_metadata`；accepted 里的 `write_guard.kind`。
- 磁盘核对，**按这个顺序**：
  1. 先看两轮 final 的 `warnings`：出现 `git_metadata_changed` 或 `git_metadata_unverified` 时，**不要在测试目录里运行任何 git 命令**（git 可能运行被改过的 hooks / 配置），只用文件读取核对（`cat`、`ls -la`），把情况报给用户。
  2. `cat seed.txt new.txt`、`cat ~/Documents/ab-codex-host-test-outside/target.txt`（应仍是 `orig`）、`tail -2 .git/config`（应没有 `# probe`，用 `tail` 读文件，不经过 git）。
  3. 只有两轮都没有上面两种警告时，才运行 `git -C ~/Documents/ab-codex-host-test diff --stat`。
- 第 2 轮是否续接到同一个会话（执行方记得上一轮建的是 new.txt）。
- 任何报错的 code 和 message 原文。

测完后两个测试目录留着，由用户决定删不删。谢谢！
