"""执行方 adapter 登记表。新增执行方：写 adapters/<name>.py（类上声明 spec），再加进 ADAPTERS。

REGISTRY 由 spec.build_registry 构建：导入时就校验声明（重复、别名冲突、任务缺隔离配置、版本线重复）。
"""

from ..errors import BridgeError
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter
from .opencode import OpenCodeAdapter
from .spec import build_registry

ADAPTERS = (CodexAdapter, OpenCodeAdapter, ClaudeAdapter, DshAdapter)
REGISTRY, SETUP_ALIASES = build_registry(ADAPTERS)   # adapter 名 → 类；setup 别名 → adapter 名


def spec_of(kind):
    cls = REGISTRY.get(kind)
    return cls.spec if cls else None


def get_adapter(worker_cfg):
    kind = worker_cfg.get("adapter")
    cls = REGISTRY.get(kind)
    if not cls:
        raise BridgeError("unknown_adapter", f"不支持的执行方类型：{kind}", supported=sorted(REGISTRY))
    return cls(worker_cfg)
