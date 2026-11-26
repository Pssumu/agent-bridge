"""执行方 adapter 登记表。新增执行方：写 adapters/<name>.py，再在这里登记。"""

from ..errors import BridgeError
from .codex import CodexAdapter
from .opencode import OpenCodeAdapter

REGISTRY = {
    "codex": CodexAdapter,
    "opencode": OpenCodeAdapter,   # DeepSeek 等模型通过 OpenCode 接入
}


def get_adapter(worker_cfg):
    kind = worker_cfg.get("adapter")
    cls = REGISTRY.get(kind)
    if not cls:
        raise BridgeError("unknown_adapter", f"不支持的执行方类型：{kind}", supported=sorted(REGISTRY))
    return cls(worker_cfg)
