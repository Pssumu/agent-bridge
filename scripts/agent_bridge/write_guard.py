"""写入保护（write guard）：写入任务的系统级写入边界，做成可替换的后端。

通用流程只认这里的接口，不碰平台细节：
- adapter 在 implement 的 TaskSpec 里声明 write_guard（后端名）；
- 桥接层在本轮私有临时目录建好之后、派发登记（发 accepted）之前调用 prepare(scope, ...)：
  后端生成本轮策略并用它做预检，失败就在 accepted 之前报错（write_guard_unavailable / sandbox_unavailable），
  走现有的派发前回滚；
- 运行器启动执行方时用 plan.wrap(cmd) 包装命令、用 plan.env(env) 补环境变量（TMPDIR 等指向本轮 tmp）。

后端：
- seatbelt：macOS 的 Seatbelt（seatbelt.py），桥接层在外面套一层默认拒绝的 sandbox-exec。
- native_sandbox：执行方自带、由 adapter 参数打开的沙箱（如 codex 的 workspace-write）；桥接层不再套一层，
  只设 TMPDIR 等。adapter 自己负责把写入范围传给执行方。
以后的 Windows 等后端在这里登记，通用流程不用改。
"""

import os
import subprocess
from dataclasses import dataclass, field

from . import egress_proxy, seatbelt, write_scope
from .errors import BridgeError

TMP_VARS = ("TMPDIR", "TMP", "TEMP")


@dataclass
class GuardPlan:
    """本轮的写入保护方案。"""
    kind: str
    tmp: str
    prefix: list = field(default_factory=list)     # 加在执行方命令前面的部分（如 sandbox-exec -p <profile>）
    warnings: list = field(default_factory=list)   # 不拦派发、但要告诉用户的情况（进 accepted 回执）
    detail: dict = field(default_factory=dict)     # 记进 meta 的这一轮（不含 profile 全文）
    # ok：桥接层用本轮实际策略做过预检；adapter_managed：执行方自带沙箱，桥接层没有验证（由 adapter 负责）
    preflight: str = "ok"
    # True：代理变量由写入保护接管（Seatbelt：执行方只能连本轮出站代理）；False：执行方自己联网（codex 在
    # 它的沙箱外调 OpenAI），保留用户的代理设置
    manage_proxy_env: bool = True
    # 紧挨着启动执行方之前再核对一次（抛 BridgeError 则不启动）：各可写根的身份没变。
    # 只能缩短竞争窗口：派发后新出现的外部硬链接、执行期间宿主侧的并发修改都不在保护范围内（已知限制）。
    recheck: object = None
    proxy: object = None   # 出站代理（egress_proxy.EgressProxy）；None = 执行方完全没有网络
    # 事后检查：(要比对的 git 元数据路径, 启动前的指纹)。执行方停下后调用 git_changes() 比对
    git_audit: object = None

    def wrap(self, cmd):
        return [*self.prefix, *cmd]

    def env(self, env):
        """执行方的环境：TMPDIR 等指向本轮 tmp；代理变量一律改成本轮出站代理（没有代理时删掉，
        免得执行方去连用户的代理端口——沙箱也不会放行）。"""
        if self.manage_proxy_env:
            out = {k: v for k, v in env.items() if k not in egress_proxy.PROXY_ENV + egress_proxy.NO_PROXY_ENV}
        else:
            out = dict(env)
        for var in TMP_VARS:
            out[var] = self.tmp
        if self.proxy is not None:
            for var in egress_proxy.PROXY_ENV:
                out[var] = self.proxy.url
        return out

    def git_changes(self):
        """执行方停下后比对 git 元数据：返回 None（没有要比对的）或 {"changed", "count", "complete", "unhashed"}。
        先用文件系统重新发现 git 入口（不运行 git），和启动前的路径取并集再比，新出现的 .git / gitdir 也算变化。
        沙箱拒绝写入时这里应当永远为空；不为空说明保护没拦住（或执行期间沙箱外有人改了），要提醒用户。"""
        if not self.git_audit:
            return None
        project, paths, (before, complete_before, _unhashed) = self.git_audit
        entries, metadirs, _repos, found_all, _raws = discover_git(project, strict=False)
        now_paths = list(dict.fromkeys(list(paths) + entries + [m for m in metadirs if _inside(m, project)]))
        after, complete_after, unhashed = git_fingerprint(now_paths)
        changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        return {"changed": changed[:20], "count": len(changed), "unhashed": unhashed,
                "complete": complete_before and complete_after and found_all}

    def close(self):
        """本轮结束（或派发前失败）时调用：停掉出站代理。可以重复调用。"""
        if self.proxy is not None:
            self.proxy.stop()   # 每条放行 / 拒绝都记在本轮目录的 egress.log 里

    def describe(self):
        return dict({"kind": self.kind, "preflight": self.preflight}, **self.detail)


def _unavailable(message, **details):
    return BridgeError("write_guard_unavailable", message, **details)


GIT_NAME = "\\.[gG][iI][tT]"          # 正则里的 .git，不分大小写（不区分大小写的磁盘上 .GIT 也是仓库）
AUDIT_HASH_LIMIT = 8 << 20            # 事后检查：单个文件超过这个大小只比元数据


def _inside(path, root):
    return path == root or os.path.commonpath([path, root]) == root


def _canon_path(path):
    """路径的规范写法（不解析最后几级的链接）：从下往上找到最近的、已存在的真实目录，用 write_scope.canonical
    取它的规范路径（去掉 /System/Volumes/Data 前缀、修正大小写），再拼回剩下的部分。判断“是否在项目里”
    必须用它：git 给的路径可能是同一目录的别名，按字符串比较会把项目里的目录当成项目外。"""
    head, tail = path, []
    while not (os.path.isdir(head) and not os.path.islink(head)):
        parent = os.path.dirname(head)
        if parent == head:
            break
        tail.append(os.path.basename(head))
        head = parent
    cur = write_scope.canonical(head)
    for part in reversed(tail):
        cur = os.path.join(cur, _entry_name(cur, part))
    return cur


def _name_key(name):
    """APFS / HFS+ 的名字等价：Unicode 组合与分解写法相同，（不区分大小写的卷上）大小写相同。"""
    import unicodedata
    return unicodedata.normalize("NFD", name).casefold()


def _entry_name(parent, name):
    """parent 里 name 这一项在磁盘上的真实拼写（git 可能用大小写或 Unicode 写法不同的别名引用它）：
    在目录项里找名字等价、lstat 身份相同的那一项。不存在就原样返回；存在却找不到唯一的一项 → 拒绝派发。"""
    try:
        st = os.lstat(os.path.join(parent, name))
    except FileNotFoundError:
        return name
    except OSError as exc:
        raise _unavailable(f"读不到 git 相关路径 {os.path.join(parent, name)}（{exc.strerror}），确认不了它是哪个文件，"
                           "不派发") from None
    entries = _listdir(parent)
    if name in entries:
        return name
    found = []
    for entry in entries:
        if _name_key(entry) != _name_key(name):
            continue
        try:
            other = os.lstat(os.path.join(parent, entry))
        except OSError:
            continue
        if (other.st_dev, other.st_ino) == (st.st_dev, st.st_ino):
            found.append(entry)
    if len(found) != 1:
        raise _unavailable("git 用到的路径在磁盘上对不上唯一的目录项（文件名别名），确认不了要保护哪个文件，不派发",
                           path=os.path.join(parent, name))
    return found[0]


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def _git_env():
    """查询 git 时用的环境：去掉所有 GIT_* 覆盖（GIT_DIR、GIT_WORK_TREE、GIT_CONFIG_* 等），不改系统 / 全局配置。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(args, cwd):
    """跑一条只读 git 命令，返回原样输出（只去掉最后一个换行，路径里的空白保留）；失败返回 None。"""
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL, env=_git_env())
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    out = p.stdout
    return out[:-1] if out.endswith("\n") else out


def _read_gitfile_raw(path):
    """`.git` 文件里写的 gitdir（按文件所在目录拼成绝对路径，不解析链接）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(4096)
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    target = text[len("gitdir:"):].strip("\n").strip()
    # 只拼基准目录、不 normpath：`链接/../x` 里的链接要留给 walk_links 按文件系统规则解析
    return os.path.join(os.path.dirname(path), target) if target else None


def _git_meta(args, gitdir):
    """对一个 git 目录（裸仓库、独立 gitdir）直接查询：--git-dir 明确指定，不靠工作树推断。"""
    try:
        p = subprocess.run(["git", f"--git-dir={gitdir}", *args], capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL, env=_git_env(), cwd=gitdir)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    out = p.stdout
    return out[:-1] if out.endswith("\n") else out


def walk_links(path, limit=40):
    """按文件系统的规则逐级解析绝对路径：返回 (解析结果, 沿途遇到的软链接)。链接后面的 `..` 回到链接目标的
    上一级（和内核、git 一致；os.path.abspath 会先把 `..` 消掉，可能指到别的目录）。不存在的部分照样往下拼。"""
    stack = list(reversed(path.split(os.sep)))
    cur, links, hops = os.sep, [], 0
    while stack:
        part = stack.pop()
        if part in ("", "."):
            continue
        if part == "..":
            cur = os.path.dirname(cur) or os.sep
            continue
        nxt = os.path.join(cur, part)
        if os.path.islink(nxt):
            hops += 1
            if hops > limit:
                raise _unavailable("git 相关路径上的软链接太多（可能是循环），确认不了它指向哪里，不派发", path=path)
            links.append(nxt)
            target = os.readlink(nxt)
            if target.startswith(os.sep):
                cur = os.sep
            stack.extend(reversed(target.split(os.sep)))
        else:
            cur = nxt
    return cur, links


CONFIG_LIST = ["config", "-z", "--list", "--show-origin", "--includes"]


def _config_entries(listing):
    """`git config -z --list --show-origin --includes` 的输出 → [(来源, 键, 值或 None)]。
    -z 格式：来源 NUL 键 [LF 值] NUL。键里可以有 `=`（includeIf 的条件），所以不能按 `=` 拆。"""
    fields = (listing or "").split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        raise _unavailable("读不懂 git 配置清单的输出，确认不了配置文件和 include 目标，不派发")
    out = []
    for origin, item in zip(fields[0::2], fields[1::2]):
        key, sep, value = item.partition("\n")
        out.append((origin, key, value if sep else None))
    return out


def _include_targets(listing, base):
    """配置里声明的 include.path / includeIf.<条件>.path 目标（按声明所在文件的目录解析；`~` 展开）。
    不管目标现在存不存在、条件现在是否成立都算：之后建出来或条件变了，就会改变 git 的配置。"""
    out = []
    for origin, key, value in _config_entries(listing):
        key = key.lower()
        if value is None or not (key == "include.path" or (key.startswith("includeif.") and key.endswith(".path"))):
            continue
        value = os.path.expanduser(value)
        if not value:
            continue
        if not os.path.isabs(value):
            if not origin.startswith("file:"):
                raise _unavailable("配置里有相对路径的 include，但看不出它写在哪个文件里，确认不了目标，不派发",
                                   include=value)
            value = os.path.join(base, os.path.dirname(origin[len("file:"):]), value)
        out.append(value if os.path.isabs(value) else os.path.join(base, value))
    return out


def _config_files(listing, base):
    """`git config --list --show-origin --includes` 的输出里所有配置文件（含 include / includeIf 读进来的）。"""
    files = []
    for origin, _key, _value in _config_entries(listing):
        if origin.startswith("file:"):
            path = os.path.join(base, origin[len("file:"):])   # 保留原始组件，交给 walk_links
            if path not in files:
                files.append(path)
    return files


def _read_gitfile(path):
    """`.git` 文件（子模块、链接工作树）：`gitdir: <路径>`，相对路径按文件所在目录解析。解析不了 → None。"""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(4096)
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    target = text[len("gitdir:"):].strip("\n").strip()
    return os.path.realpath(os.path.join(os.path.dirname(path), target)) if target else None


def _looks_bare(path):
    return os.path.isfile(os.path.join(path, "HEAD")) and os.path.isdir(os.path.join(path, "objects")) \
        and os.path.isdir(os.path.join(path, "refs"))


def discover_git(project, limit=None, strict=True):
    """只读文件系统、不运行 git：项目里的 git 入口（名字不分大小写的 .git）、它们指向的 gitdir / commondir、
    看起来像裸仓库或独立 gitdir 的目录。返回 (入口列表, 元数据目录列表, 含 .git 的仓库目录, 是否完整)。
    strict=True 时解析不了的 .git 文件 / 链接抛 write_guard_unavailable。"""
    limit = seatbelt.HARDLINK_SCAN_LIMIT if limit is None else limit
    entries, metadirs, repos, errors, raws = [], [], set(), [], []
    count = 0

    def commondir_of(gitdir):
        common = os.path.join(gitdir, "commondir")
        if os.path.lexists(common):
            raws.append(common)     # 指针文件本身（可能是链接）：git 每次都读它，换掉它就能指到另一套元数据
        if os.path.isfile(common):
            with open(common, encoding="utf-8", errors="replace") as fh:
                raw = os.path.join(gitdir, fh.read().strip("\n").strip())   # 保留原始组件，交给 walk_links
            raws.append(raw)
            return os.path.realpath(raw)
        return None

    for dirpath, dirnames, filenames in os.walk(project, onerror=errors.append):
        count += len(filenames)
        if count > limit:
            return entries, metadirs, repos, False, raws
        for name in dirnames + filenames:
            if name.lower() != ".git":
                continue
            entry = os.path.join(dirpath, name)
            entries.append(entry)
            repos.add(dirpath)
            if os.path.islink(entry):
                raws.append(entry)          # 链接形式的 .git：沿途的链接也要保护
            if os.path.islink(entry) or os.path.isfile(entry):
                if os.path.isfile(entry) and not os.path.islink(entry):
                    raw = _read_gitfile_raw(entry)
                    if raw:
                        raws.append(raw)
                gitdir = os.path.realpath(entry) if os.path.islink(entry) else _read_gitfile(entry)
                if not gitdir or not os.path.isdir(gitdir):
                    if strict:
                        raise _unavailable("项目里有解析不了的 .git 文件或链接，确认不了它指向哪里，不派发",
                                           entry=entry)
                    continue
            else:
                gitdir = os.path.realpath(entry)
            for meta in (gitdir, commondir_of(gitdir)):
                if meta and meta not in metadirs:
                    metadirs.append(meta)
        if dirpath != project and _looks_bare(dirpath) and dirpath not in metadirs:
            metadirs.append(dirpath)
        dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
    return entries, metadirs, repos, not errors, raws


def git_protections(project, limit=None, other_roots=()):
    """项目里不能让执行方写的 git 位置（用户决定，2026-11-28）：git 会在用户下次执行 git 命令时、在沙箱外自动运行
    其中的程序（hooks、config 里的 core.fsmonitor / core.hooksPath / 别名 / filter 等），还能改远程地址和历史。
    - 项目里所有层级、名字不分大小写的 .git（目录、文件或链接；含新建）；
    - 每个 git 入口实际的 gitdir 和 commondir（落在项目里的）；项目里的裸仓库 / 独立 gitdir；
    - 每个仓库（工作树用 -C、裸仓库 / gitdir 用 --git-dir，都去掉 GIT_* 环境）实际生效的 hooks 目录，以及
      它读到的所有配置文件（含 include / includeIf 读进来的）——落在项目里的都保护；
    - 决定这些路径解析结果、落在项目里的中间软链接本身（换掉链接就能把 git 指到别处）。
    无法安全保护时拒绝派发（write_guard_unavailable）：项目本身在 git 元数据里（.git 里的某个目录、裸仓库、
    gitdir）、`.git` 文件解析不了、已发现仓库的查询失败、要保护的目录是项目根或包含项目、扫描不完整、
    git 会用到的路径落在其他可写根（other_roots：执行方状态叶子、本轮 tmp）里。
    返回 (正则列表, 目录列表, 给人看的说明, 事后检查要比对的路径)。"""
    parts = project.split(os.sep)
    if any(part.lower() == ".git" for part in parts) or _looks_bare(project) or \
            _git(["rev-parse", "--is-bare-repository"], project) == "true" or \
            _git(["rev-parse", "--is-inside-git-dir"], project) == "true":
        raise _unavailable("可写目录本身在 git 元数据里（.git 里面、裸仓库或 gitdir），执行方能直接改 config 和 hooks，"
                           "不派发", project=project)
    regexes = [f"^{seatbelt.regex_path(project)}/(.*/)?{GIT_NAME}(/|$)"]
    entries, metadirs, repos, complete, raws = discover_git(project, limit)
    if not complete:
        raise _unavailable("可写目录太大或有读不了的子目录，确认不了 git 元数据都受保护，不派发")
    subpaths, shown, audit = [], [".git（所有层级，不分大小写）"], list(entries)
    others = [_canon_path(r) for r in other_roots if r != project]

    def covered(path):
        return any(_inside(path, a) for a in entries + subpaths)

    def protect(path, why):
        if path == project or _inside(project, path):
            raise _unavailable(f"{why}就是可写目录本身或包含它，无法只保护它而不挡住整个项目，不派发",
                               path=path, reason=why)
        if not covered(path):
            subpaths.append(path)
            shown.append(f"{os.path.relpath(path, project)}（{why}）")
        if path not in audit:
            audit.append(path)

    def protect_resolved(raw, why):
        """按文件系统规则解析 raw（未解析的绝对路径）：沿途落在项目里的软链接本身、以及落在项目里的解析结果都保护。"""
        resolved, links = walk_links(raw)
        links = [_canon_path(link) for link in links]
        resolved = _canon_path(resolved)
        for path in links + [resolved]:
            for root in others:
                if _inside(path, root) or _inside(root, path):
                    raise _unavailable(f"仓库的{why}指向执行方的其他可写目录（状态目录或本轮临时目录），"
                                       "没法在不挡住执行方的情况下保护它，不派发", path=path, root=root)
        for link in links:
            if _inside(link, project) and link != project:
                protect(link, "路径上的软链接")
        if _inside(resolved, project):
            protect(resolved, why)

    metadirs = list(dict.fromkeys(_canon_path(m) for m in metadirs))
    for meta in metadirs:
        if _inside(meta, project):
            protect(meta, "git 目录（gitdir / commondir / 裸仓库）")
    for raw in raws:
        protect_resolved(raw, "git 目录（gitdir / commondir / 裸仓库）")
    queries = [("tree", repo) for repo in sorted(repos)]
    if project not in repos and _git(["rev-parse", "--is-inside-work-tree"], project) == "true":
        queries.append(("tree", project))   # 项目是外层仓库的子目录：外层仓库的配置可能指进项目
    queries += [("meta", meta) for meta in metadirs if _inside(meta, project) and _looks_bare(meta)]
    for kind, where in queries:
        run = (lambda args: _git(args, where)) if kind == "tree" else (lambda args: _git_meta(args, where))
        hooks = run(["rev-parse", "--git-path", "hooks"])
        listing = run(CONFIG_LIST)
        if hooks is None or listing is None:
            raise _unavailable("查不出仓库实际使用的 hooks 目录或配置文件，确认不了它们不在可写目录里，不派发",
                               repo=where)
        protect_resolved(os.path.join(where, hooks), "hooks 目录")     # git 原样给的路径，不先 normpath
        for cfg_file in _config_files(listing, where):
            protect_resolved(cfg_file, "git 配置文件")
        for target in _include_targets(listing, where):
            protect_resolved(target, "git 配置 include 的目标")
    return regexes, subpaths, shown, audit


def protected_hardlinks(roots, project, subpaths, limit=None):
    """在所有可写根（project、state、tmp）上统一检查：同一个 inode 既有受保护的路径（project 里任何 .git 下面，
    或受保护目录里）、又有可写的路径，经可写入口就能改到受保护的那份。返回这样的可写路径（最多 20 个）和
    是否完整扫描（超过上限或遍历出错 → 不完整）。"""
    import stat as _stat
    limit = seatbelt.HARDLINK_SCAN_LIMIT if limit is None else limit
    by_inode, errors, count = {}, [], 0
    for root in dict.fromkeys(roots):
        for dirpath, _dirs, filenames in os.walk(root, onerror=errors.append):
            count += len(filenames)
            if count > limit:
                return [], False
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    continue
                except OSError as exc:      # 读不了的目录项：分不清它在受保护的一侧还是可写的一侧
                    errors.append(exc)
                    continue
                if _stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    by_inode.setdefault((st.st_dev, st.st_ino), set()).add(path)

    def is_protected(path):
        if not _inside(path, project):
            return False
        rel = os.path.relpath(path, project).split(os.sep)
        return any(part.lower() == ".git" for part in rel) or any(_inside(path, p) for p in subpaths)

    bad = []
    for paths in by_inode.values():
        flags = {p: is_protected(p) for p in paths}
        if any(flags.values()) and not all(flags.values()):
            bad += sorted(p for p, f in flags.items() if not f)
    return bad[:20], not errors


def git_fingerprint(paths):
    """git 元数据的指纹（事后检查用）：每个条目的类型、权限位、大小、inode、mtime、链接目标，普通文件（不含
    objects/ 下的、不超过 AUDIT_HASH_LIMIT 的）再加 SHA-256。只读文件系统，不运行 git。
    返回 (指纹, 是否完整, 只比了元数据没比内容的文件数)。遍历出错 → 不完整。"""
    import hashlib
    out, state = {}, {"complete": True, "unhashed": 0}

    def fail(_exc=None):
        state["complete"] = False

    def add(path):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError:
            fail()
            return
        import stat as _stat
        mode = st.st_mode
        kind = "l" if _stat.S_ISLNK(mode) else "d" if _stat.S_ISDIR(mode) else "f" if _stat.S_ISREG(mode) else "s"
        rec = [kind, mode & 0o7777, st.st_size, st.st_ino, st.st_mtime_ns]
        if kind == "l":
            rec.append(os.readlink(path))
        elif kind == "s":
            fail()          # FIFO、设备、socket 之类：不打开（会卡住），这次比对算未验证
        elif kind == "f":
            if st.st_size <= AUDIT_HASH_LIMIT and f"{os.sep}objects{os.sep}" not in path:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    try:
                        fst = os.fstat(fd)
                        if not _stat.S_ISREG(fst.st_mode) or fst.st_ino != st.st_ino:
                            fail()          # 打开的时候被换掉了
                        else:
                            h = hashlib.sha256()
                            for chunk in iter(lambda: os.read(fd, 1 << 20), b""):
                                h.update(chunk)
                            rec.append(h.hexdigest())
                    finally:
                        os.close(fd)
                except OSError:
                    fail()
            else:
                state["unhashed"] += 1
        out[path] = rec

    for root in dict.fromkeys(paths):
        add(root)
        if os.path.isdir(root) and not os.path.islink(root):
            for dirpath, dirnames, filenames in os.walk(root, onerror=fail):
                for name in dirnames + filenames:
                    add(os.path.join(dirpath, name))
    return out, state["complete"], state["unhashed"]


class SeatbeltGuard:
    kind = "seatbelt"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        """scope：本轮写入范围 {"project", "state": [...], "tmp"}；probe_dir：范围外、桥接层自己的目录（本轮目录），
        预检用它确认“范围外写不进去”；registered：project 登记时的 {"path", "dev", "ino"}。
        params：adapter 登记的 {"mach_services", "sysctls", "egress_hosts"}。egress_hosts 非空时起一个出站代理，
        沙箱里只放行连它；代理只转发到这些主机的 443 端口（见 egress_proxy.py）。
        策略、预检和回执用的是同一组已登记的真实路径：生成策略前后都核对目录身份。"""
        params = params or {}
        roots = list(dict.fromkeys([scope["project"], *scope.get("state", []), scope["tmp"]]))
        ids = self._identities(roots)
        if registered and (registered.get("path") != scope["project"] or
                           ids[scope["project"]] != (registered.get("dev"), registered.get("ino"))):
            raise _unavailable("可写目录和登记的不是同一个目录，不生成写入保护策略", project=scope["project"])

        def same_roots():
            if self._identities(roots) != ids:
                raise _unavailable("生成写入保护策略期间或之后可写目录变了（被替换或移动），不启动", roots=roots)

        # 硬链接每轮只在这里（派发前）扫一次；扫描可能要一两秒，扫完核对一次目录身份
        self._check_hardlinks(roots)
        same_roots()
        proxy = None
        hosts = params.get("egress_hosts", ())
        try:
            if hosts:
                try:
                    proxy = egress_proxy.EgressProxy(hosts, log_path=os.path.join(probe_dir, "egress.log"))
                except egress_proxy.ProxyConfigError as exc:
                    raise BridgeError("proxy_config_invalid", str(exc)) from None
                proxy.start()
            others = [r for r in roots if r != scope["project"]]
            deny_regexes, deny_subpaths, protected, audit = git_protections(scope["project"], other_roots=others)
            linked, scanned = protected_hardlinks(roots, scope["project"], deny_subpaths)
            if linked or not scanned:
                raise _unavailable("可写目录里有文件和受保护的 git 元数据共用 inode（硬链接），经可写路径就能改到 git "
                                   "元数据，不派发；请让用户处理这些文件", hardlinks=linked[:5])
            profile = seatbelt.build_profile(roots, mach_services=params.get("mach_services", ()),
                                             sysctls=params.get("sysctls", ()),
                                             proxy_port=proxy.port if proxy else None,
                                             deny_regexes=deny_regexes, deny_subpaths=deny_subpaths)
            seatbelt.preflight(profile, roots, probe_dir, proxy_port=proxy.port if proxy else None)
            same_roots()
            if git_protections(scope["project"], other_roots=others)[:2] != (deny_regexes, deny_subpaths):   # 生成策略期间 git 布局变了
                raise _unavailable("生成写入保护策略期间项目里的 git 布局变了，不派发", project=scope["project"])
            baseline = git_fingerprint(audit)
        except BaseException:
            if proxy is not None:
                proxy.stop()
            raise
        detail = {"backend": "sandbox-exec", "roots": roots, "protected": protected}
        if proxy is not None:
            detail["egress"] = proxy.describe()
        # 启动前（pre_spawn）只再核对目录身份（不到 1 毫秒），不重扫硬链接：派发前到启动之间新出现的
        # 外部硬链接不在保护范围内（用户接受的极短空档，见方案文档“第 2 步收尾时的用户决定”）
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], prefix=seatbelt.wrap([], profile),
                         warnings=list(proxy.warnings) if proxy else [], detail=detail, recheck=same_roots,
                         proxy=proxy, git_audit=(scope["project"], audit, baseline))

    @staticmethod
    def _check_hardlinks(roots):
        linked, complete = seatbelt.external_hardlinks(roots)
        if not complete:
            raise _unavailable("可写目录太大（文件超过扫描上限）或有读不了的子目录，确认不了里面有没有和目录外共用的"
                               "硬链接，不派发", roots=roots, limit=seatbelt.HARDLINK_SCAN_LIMIT)
        if linked:
            raise _unavailable("可写目录里有和目录外文件共用 inode 的硬链接：系统沙箱按路径判断，经这些路径写入会改到"
                               "外面那份，不派发。请让用户处理这些文件（例如复制一份替换硬链接）后再试",
                               hardlinks=linked[:5])

    @staticmethod
    def _identities(roots):
        out = {}
        for root in roots:
            if os.path.realpath(root) != root:
                raise _unavailable(f"可写目录不是真实路径（路径里有链接）：{root}", path=root)
            try:
                st = os.stat(root)
            except OSError as exc:
                raise _unavailable(f"读不到可写目录：{root}（{exc.strerror}）", path=root) from None
            out[root] = (st.st_dev, st.st_ino)
        return out


class NativeSandboxGuard:
    """执行方自带的沙箱：写入范围由 adapter 通过启动参数传给执行方，桥接层不套外层、也不声称预检通过。
    adapter 启用前必须有该执行方 + 版本的真实验收证据（第 4 步）。"""
    kind = "native_sandbox"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], detail={"backend": "adapter"},
                         preflight="adapter_managed", manage_proxy_env=False)


class PassthroughGuard:
    """只给测试用：假执行方跑不进真沙箱时，让写入流程的其余部分照常测试。不包装命令，回执里标成 test-passthrough。
    三个条件同时满足才生效：AGENT_BRIDGE_TESTING=1、AGENT_BRIDGE_TEST_GUARD=passthrough、执行方程序在本仓库的
    tests/ 目录下（真实执行方永远不在那里；安装出去的副本没有 tests/，这条路径根本走不通）。"""
    kind = "test-passthrough"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], detail={"backend": "none"}, preflight="test")


GUARDS = {g.kind: g for g in (SeatbeltGuard(), NativeSandboxGuard())}


TESTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tests")


def _test_worker(bin_path):
    if not bin_path or not os.path.isdir(TESTS_DIR):
        return False
    real, tests = os.path.realpath(bin_path), os.path.realpath(TESTS_DIR)
    return os.path.commonpath([real, tests]) == tests


def get_guard(kind, worker=None, bin_path=None):
    if kind and os.environ.get("AGENT_BRIDGE_TESTING") == "1" and \
            os.environ.get("AGENT_BRIDGE_TEST_GUARD") == "passthrough" and _test_worker(bin_path):
        return PassthroughGuard()
    guard = GUARDS.get(kind)
    if not guard:
        raise BridgeError("write_guard_unavailable",
                          f"执行方 {worker or '?'} 的写入任务没有可用的系统级写入保护，不派发；只读审核不受影响",
                          worker=worker, write_guard=kind)
    return guard
