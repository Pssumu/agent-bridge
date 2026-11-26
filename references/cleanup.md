# 清理附件副本

只删附件副本（`inputs/`）。会话绑定、状态、请求和回执都保留，已结束的话题清理后仍能续接（执行方会被告知副本已清理）。

- 手动模式（`cleanup.mode = manual`）：只有用户要求时才执行。
- 自动模式（`auto`）：每次 `send` 开始时清理超过 `keep_days` 的附件，不需要你做什么。

命令：

```
agent-bridge clean --dry-run                 # 先看会删哪些
agent-bridge clean --older-than 30d          # 删 30 天前结束的
agent-bridge clean --run <run_id>            # 只删这个 run 的
agent-bridge clean                           # 删所有已结束 run 的附件
```

正在运行的 run 不会被清理。告诉用户：已发给执行方的内容留在它的会话历史里，删本地副本收不回来；原文件由用户自己管理。
