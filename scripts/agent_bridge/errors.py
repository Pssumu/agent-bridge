"""错误类型与退出码。退出码是主窗口 agent 判断下一步的依据，不要随意改。"""

EXIT_OK = 0          # 成功
EXIT_FAILED = 1      # 执行方运行失败、超时、回复不合格
EXIT_USAGE = 2       # 参数、配置、附件等问题，未派发
EXIT_NEEDS_USER = 3  # 需要用户决定（会话冲突、找不回会话等），未派发
EXIT_INTERRUPTED = 130  # 运行中被中断，已写终态并发 final


class BridgeError(Exception):
    exit_code = EXIT_USAGE
    event = "error"

    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def to_event(self):
        out = {"event": self.event, "code": self.code, "message": self.message}
        out.update(self.details)
        return out


class NeedsUser(BridgeError):
    exit_code = EXIT_NEEDS_USER
    event = "needs_user"


class LockBusy(BridgeError):
    def __init__(self, path):
        super().__init__("busy", "另一个进程正在使用这条记录，请稍后再试", lock=path)
