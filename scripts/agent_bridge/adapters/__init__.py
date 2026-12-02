"""执行方 adapter 登记表。新增执行方：写 adapters/<name>.py（类上声明 spec），再加进 ADAPTERS。

REGISTRY 由 spec.build_registry 构建：导入时就校验声明（重复、别名冲突、任务缺隔离配置、版本线重复）。
"""

from ..errors import BridgeError
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter
from .spec import build_registry

ADAPTERS = (CodexAdapter, ClaudeAdapter, DshAdapter)
REGISTRY, SETUP_ALIASES = build_registry(ADAPTERS)   # adapter 名 → 类；setup 别名 → adapter 名
# 移除了的 adapter → 移除它的版本。历史 run 和旧配置里还会出现它们：只能查看，不能派发
REMOVED_ADAPTERS = {"opencode": "0.6.1"}


def spec_of(kind):
    cls = REGISTRY.get(kind)
    return cls.spec if cls else None


def get_adapter(worker_cfg):
    kind = worker_cfg.get("adapter")
    cls = REGISTRY.get(kind)
    if not cls:
        if kind in REMOVED_ADAPTERS:
            raise BridgeError("unknown_adapter", f"执行方类型 {kind} 在 {REMOVED_ADAPTERS[kind]} 移除了；请用 "
                              "agent-bridge setup --non-interactive --force --remove-worker <执行方名> 删掉它，"
                              "或用 --adapter <执行方名>=dsh 改绑（见 references/setup.md）",
                              adapter=kind, supported=sorted(REGISTRY))
        raise BridgeError("unknown_adapter", f"不支持的执行方类型：{kind}", supported=sorted(REGISTRY))
    return cls(worker_cfg)
