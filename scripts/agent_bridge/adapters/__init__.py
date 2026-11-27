"""执行方 adapter 登记表。新增执行方：写 adapters/<name>.py，再在这里登记。"""

from ..errors import BridgeError
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter
from .opencode import OpenCodeAdapter

REGISTRY = {
    "codex": CodexAdapter,
    "opencode": OpenCodeAdapter,   # DeepSeek 等模型通过 OpenCode 接入
    "claude": ClaudeAdapter,       # Claude Code 当执行方（主窗口是 Codex 等时用）
    "dsh": DshAdapter,             # DeepSeek 官方 harness（DeepSeek Harness headless）
}


def get_adapter(worker_cfg):
    kind = worker_cfg.get("adapter")
    cls = REGISTRY.get(kind)
    if not cls:
        raise BridgeError("unknown_adapter", f"不支持的执行方类型：{kind}", supported=sorted(REGISTRY))
    return cls(worker_cfg)
