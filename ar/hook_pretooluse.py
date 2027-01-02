"""P0-1 的 Claude Code PreToolUse hook：拒绝 agent 改动锁定或受保护的路径；改代码前提交 git 检查点。

由 .claude/settings.json 调用：<python 绝对路径> -I -m ar.hook_pretooluse
  -I：隔离模式，不把当前目录放进 sys.path，项目里伪造的 ar/、yaml.py 劫持不了 hook。
退出码：2 = 拒绝（原因写 stderr，反馈给模型）；0 = 放行。任何异常都保守拒绝。

命令检查的思路：用 shell_lex 切成子命令，只看"写入的目标"（重定向目标、rm/mv/cp 目标、
PowerShell 写入 cmdlet 的路径参数、git 会改工作区的子命令、内联代码和 heredoc 里的写操作），
读操作（cat、grep、python eval/metric.py > runs/log）一律放行，减少误杀。
覆盖不到的（写脚本文件再执行、程序内部写文件等）由 ar lock verify 兜底，见 locks.py 顶部说明。
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import posixpath
import re
import sys
from pathlib import Path

from . import locks, shell_lex
from .common import ARError, find_project_root
from .shell_lex import Word

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
COMMAND_TOOLS = {"Bash", "PowerShell"}
# 远程执行命令的 MCP 工具：任意服务器名下的 ssh_exec（和模板 settings.json 里第二组 matcher 一致）
REMOTE_TOOL = re.compile(r"mcp__.+__ssh_exec")
# 能把文字变成"用户消息"的工具：只检查其中有没有转述豁免口令
PROMPT_TOOLS = {"CronCreate", "ScheduleWakeup", "RemoteTrigger", "SendMessage"}
EXEMPT_WORD = re.compile(r"豁免|exempt", re.IGNORECASE)
EXEMPT_CMD = re.compile(r"\s*(?:python\s+-m\s+)?ar\s+exempt\s+(?:add|remove)\s+[0-9a-fA-F-]{36}"
                        r"(?:\s+--reason\s+(?:\"[^\"`$\\]*\"|'[^']*'|[^\s;&|<>`$()'\"\\]+))?\s*")
AS_USER = re.compile(r"\bsend-message\b.*--?as-user\b", re.I | re.S)
AGAIN_CMD = re.compile(r"\s*(?:python\s+-m\s+)?ar\s+handoff\s+(?:alive\s+HO-\d{8}-\d{6}|launch\s+HO-\d{8}-\d{6}(?:\s+--again|\s+--session\s+[\w.-]+)*\s+--again"
                       r"(?:\s+--session\s+[\w.-]+|\s+--to\s+(?:claude|gemini|codex))*)\s*")
TELL_TOOL = re.compile(r"SendMessage|mcp__.+__send_message")      # 已交接的旧对话还能用它叫醒新对话
CODE_EXT = {".py", ".sh", ".yaml", ".yml", ".json", ".toml", ".cfg", ".ini", ".txt", ".md", ".ipynb"}
# 通过命令写这些后缀的文件也先提交检查点（不含 .txt/.md/.json：多为日志和结果）
CMD_CODE_EXT = {".py", ".sh", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".ipynb"}
HUMAN_ONLY = {"unlock": "解锁", "rewitness": "重建见证副本", "approve-human": "批准多种子实验",
              "record-hc2": "批准方案"}
HUMAN_ONLY_CODE = re.compile(r"locks\.unlock|import\s+unlock|approve_human|record_hc2|rewitness|_save_locks|exempt_add|exempt_remove|ar_exempt|ar_grants|_consume_grant")

KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "time", "esac"}
# 包装命令 → 需要带值的选项
WRAPPERS = {"sudo": {"-u", "-g"}, "nohup": set(), "env": {"-u", "-C", "--unset", "--chdir"}, "exec": {"-a"},
            "command": set(), "nice": {"-n"}, "ionice": {"-c", "-n"}, "stdbuf": {"-i", "-o", "-e"},
            "timeout": {"-s", "-k", "--signal", "--kill-after"}, "setsid": set(), "winpty": set(),
            "xargs": {"-I", "-n", "-P", "-L", "-d", "-a", "-E", "-s"}}

REMOVE = {"rm", "rmdir", "unlink", "shred", "del", "erase", "rd", "remove-item", "ri", "clear-content", "clc"}
ATTR = {"chmod", "chown", "chgrp"}                          # 第一个参数是权限/属主
PLAIN_WRITE = {"truncate", "touch", "mkdir", "md", "tee", "tee-object", "dos2unix", "unix2dos"}
LINK = {"ln", "mklink"}
COPY = {"cp", "install", "copy", "copy-item", "cpi", "xcopy", "robocopy", "rsync", "scp"}
RENAME = {"ren", "rename", "rename-item", "rni"}
MOVE = {"mv", "move", "move-item", "mi"} | RENAME
PS_FIRST_PATH = {"set-content", "sc", "add-content", "ac", "out-file", "set-itemproperty", "sp", "new-item", "ni",
                 "export-csv", "epcsv"}
WRITE_CMDS = REMOVE | ATTR | PLAIN_WRITE | LINK | COPY | MOVE | PS_FIRST_PATH | {"sed", "dd", "patch"}
PS_VALUE_OPTS = {"-Path", "-LiteralPath", "-Destination", "-FilePath", "-Value", "-Encoding", "-ItemType",
                 "-Name", "-NewName", "-Target", "-Filter", "-Include", "-Exclude", "-InputObject", "-Delimiter"}
# 会原地改文件的格式化工具 → 只检查不改的选项
FORMATTERS = {"black": {"--check", "--diff"}, "isort": {"--check", "--check-only", "-c", "--diff"}}
OTHER_FORMATTERS = {"ruff", "autopep8", "yapf"}
CD_CMDS = {"cd", "pushd", "set-location", "sl", "chdir", "push-location"}
POPD_CMDS = {"popd", "pop-location"}
NOT_CODE_DIRS = {"runs", "reviews", "checks", "queue", "night_reports", "."}
PY_INTERP = re.compile(r"^(python[\d.]*w?|py|ipython[\d.]*)$")
OTHER_INTERP = {"node", "perl", "ruby", "deno", "bun"}

# 短选项里要带值的字母（按 getopt：在簇中间出现时，后面的字符都是它的值）
SHORT_VALUE = {
    "curl": set("dDeEFHKmorTuUwxXYyzAbcCQt"),
    "wget": set("oaOPeiBtTwQlARDIXU"),
    "patch": set("pidForBDVYzg"),
}
TAR_VALUE = set("fCbTXVLNgK")                    # tar 要带值的字母（短选项簇和老式写法都按它取值）
BLOCK_OPEN, BLOCK_CLOSE = {"if", "while", "until", "for", "case", "select"}, {"fi", "done", "esac"}
MAX_STATES = 16                                  # 目录候选状态的上限，超过就按"目录不确定"处理


def _expand_short(name: str, rest: list) -> list:
    """-sLo FILE → -s -L -o FILE；-oFILE → -o FILE。不认识的命令原样返回。"""
    vals = SHORT_VALUE.get(name)
    if not vals:
        return rest
    out = []
    for w in rest:
        t = w.text
        if not re.match(r"^-[A-Za-z].", t) or t.startswith("--"):
            out.append(w)
            continue
        body = t[1:]
        for k, ch in enumerate(body):
            out.append(Word("-" + ch, w.var))
            if ch in vals:
                if body[k + 1:]:
                    out.append(Word(body[k + 1:], w.var, w.glob))
                break
    return out

SHELLS = {"bash", "sh", "zsh", "dash"}
PWSH = {"powershell", "pwsh"}
# 非 Python 内联代码（以及无法解析的 Python）里的写操作特征
CODE_WRITE_RE = re.compile(
    r"""open\([^)]*['"][rb]*[wax+]|write_text|write_bytes|\bos\.(remove|unlink|rename|replace|rmdir|truncate|chmod|system)|"""
    r"""\.unlink\(|\.rename\(|rmtree|shutil\.(copy|move)|subprocess|popen|writeFile|appendFile|\brmSync|unlinkSync|"""
    r"""renameSync|copyFile|\bunlink\b|open\s*\(?[^;]*['"]>|\[(System\.)?IO\.(File|Directory|StreamWriter)""", re.IGNORECASE)
PS_DOTNET_WRITE = re.compile(
    r"\[(System\.)?IO\.(File|Directory)\]::(Write|Append|Delete|Move|Copy|Create|Replace|Open)|IO\.StreamWriter",
    re.IGNORECASE)
GIT_ALWAYS_DENY = {"am", "rebase", "revert", "cherry-pick", "merge", "pull", "filter-branch",
                   "filter-repo", "read-tree", "checkout-index"}
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
ENV_PREFIX = re.compile(r"^(?:\$\{(\w+)\}|\$env:(\w+)|\$(\w+))", re.IGNORECASE)
SAFE_ENV = {"HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"}


class Deny(Exception):
    pass


def _cmd_name(tok: str) -> str:
    n = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat)$", "", n)


def _braces(p: str) -> list[str]:
    """展开 {a,b}。"""
    m = re.search(r"\{([^{}]*,[^{}]*)\}", p)
    if not m:
        return [p]
    return [y for x in m.group(1).split(",") for y in _braces(p[:m.start()] + x + p[m.end():])]


def _split(rest: list[Word], value_opts: set[str] = frozenset()) -> tuple[list[Word], dict[str, list[Word]]]:
    """拆成位置参数和带值选项（支持 --opt=值、-Opt:值 和分开写）。
    单字母选项区分大小写（cp 的 -t 和 -T 不同），长选项统一小写比较。"""
    def norm(t):
        return t if len(t) == 2 else t.lower()
    vals = {norm(o) for o in value_opts}
    pos, opts, i = [], {}, 0
    while i < len(rest):
        w, t = rest[i], rest[i].text
        if t == "--":
            pos += rest[i + 1:]
            break
        if t.startswith("-") and len(t) > 1:
            m = re.match(r"(--?[A-Za-z][\w-]*)[=:](.*)$", t, re.S)
            if m and norm(m.group(1)) in vals:
                opts.setdefault(norm(m.group(1)), []).append(Word(m.group(2), w.var, w.glob))
            elif norm(t) in vals and i + 1 < len(rest):
                opts.setdefault(norm(t), []).append(rest[i + 1])
                i += 1
                while i + 1 < len(rest) and rest[i + 1].listed:      # -Path a,b
                    opts[norm(t)].append(rest[i + 1])
                    i += 1
            else:
                opts.setdefault(norm(t), [])
        else:
            pos.append(w)
        i += 1
    return pos, opts


class Checker:
    def __init__(self, root: Path, cwd: str, remote: bool = False):
        self.root, self.remote = root, remote
        # 远端：相对路径按"远端项目根"理解，用占位根 /@project
        self.cwd = "/@project" if remote else cwd
        self.wrote_code = False
        self.prev, self.dirs = self.cwd, []      # cd - 和 pushd/popd 用；cwd 为 None 表示无法静态确定
        # cd/pushd/popd 可能没生效（条件执行、目录不存在）时，还可能处在的其他状态：[(cwd, prev, dirs元组)]
        self.alts: list = []
        self.uses_git = False                    # 命令里用到 git：备份时不能动 HEAD
        self.rroot = "/@project"                 # 远端：第一次 cd 到的绝对目录视为远端项目根
        self.piped = False                       # 当前命令的路径可能来自 PowerShell 管道
        self.block = 0                           # 在 if/for/while/case/{ } 里：里面的 cd 不一定执行

    # ---------- 路径 ----------
    def _abs(self, p: str) -> str:
        p = p.replace("\\", "/")
        if self.cwd is None and not re.match(r"^(/|~|[A-Za-z]:/)", p):
            raise Deny(f"前面 cd 的目标含变量，无法判断相对路径 {p} 落在哪里。请 cd 到字面路径，或直接写绝对路径。")
        if self.remote:
            p = "/@home" + p[1:] if p.startswith("~") else p
            return posixpath.normpath(posixpath.join(self.cwd or "/", p))
        if p.startswith("~"):
            p = os.path.expanduser(p)
        if os.name == "nt":                                   # Git Bash 的 /c/... 写法
            m = re.match(r"^/([a-zA-Z])(/.*)?$", p)
            if m:
                p = f"{m.group(1)}:{m.group(2) or '/'}"
        return os.path.abspath(os.path.join(self.cwd or "/", p))

    def _hit(self, ap: str, ancestors: bool) -> str | None:
        if not self.remote:
            return locks.is_protected(self.root, ap, include_ancestors=ancestors)
        names = [*locks.locked_paths(self.root), locks.LOCKS_FILE, "STATE.yaml"]
        if ap == self.rroot or ap.startswith(self.rroot + "/"):
            for lp in names:                                 # 直接 cd 进了锁定目录
                if f"/{lp}/" in self.rroot + "/":
                    return lp
            rel = ap[len(self.rroot):].strip("/")
            for lp in [*names, ".claude", ".git"]:
                if rel == lp or rel.startswith(lp + "/") or (ancestors and (not rel or lp.startswith(rel + "/"))):
                    return lp
            return None
        # 远端绝对路径不知道项目根在哪：路径里连续出现锁定路径就算命中（偏保守）
        for lp in names:
            if f"/{lp}/" in ap + "/":
                return lp
        return None

    def _state(self):
        return self.cwd, self.prev, list(self.dirs), list(self.alts)

    def _restore(self, st):
        self.cwd, self.prev, self.dirs, self.alts = st[0], st[1], list(st[2]), list(st[3])

    def target(self, w: Word | str, *, ancestors: bool, what: str):
        """目标路径按当前目录检查；前面的 cd 不一定生效时，按每个可能的目录都检查一遍。"""
        self._target1(w, ancestors=ancestors, what=what)
        saved = self.cwd
        try:
            for a in self.alts:
                self.cwd = a[0]
                self._target1(w, ancestors=ancestors, what=what)
        finally:
            self.cwd = saved

    def _target1(self, w: Word | str, *, ancestors: bool, what: str):
        if isinstance(w, str):
            w = Word(w)
        p = w.text.strip()
        if not p or p.lower() in {"-", "nul", "$null"} or (p.startswith("/dev/") and ".." not in p):
            return
        if w.var:
            m = ENV_PREFIX.match(p)
            name = next((g for g in m.groups() if g), "").upper() if m else ""
            if name in SAFE_ENV and os.environ.get(name) and not self.remote:
                p = os.environ[name] + p[m.end():]
            if re.search(r"[$`]", p):
                self._var_target(p, what)
                return
        for q in _braces(p) if w.glob else [p]:
            if w.glob and re.search(r"[*?\[]", q):
                self._glob(q, what)
                continue
            ap = self._abs(q)
            hit = self._hit(ap, ancestors)
            if hit:
                raise Deny(f"{what}会改动锁定/受保护路径 {hit}（目标 {q}）。")
            self._note(ap)

    def _note(self, ap: str):
        """记下命令会写项目内的代码文件（用来触发检查点）。"""
        if self.remote:
            return
        rel = locks.rel_of(self.root, ap)
        top = rel.split("/")[0] if rel else "."
        ext = Path(ap).suffix.lower()
        if top not in NOT_CODE_DIRS and (ext in CMD_CODE_EXT or os.path.isdir(ap) or
                                         (ext == ".json" and top in {"configs", "src", "eval"})):
            self.wrote_code = True

    def _var_target(self, p: str, what: str):
        """runs/s_$seed.log 这类：变量前的字面目录明确、且和受保护路径无关时放行。"""
        prefix = re.split(r"[$`]", p, maxsplit=1)[0].replace("\\", "/")
        d = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        if not d or ".." in p or self._hit(self._abs(d), True):
            raise Deny(f"{what}的目标 {p!r} 含变量或命令替换，hook 无法判断是否指向锁定路径。"
                       f"请改用字面路径，或至少写明安全的目录前缀（例如 runs/xxx_$seed.log）。")

    def _glob(self, pat: str, what: str):
        pat = pat.replace("\\", "/")
        prefix = re.split(r"[*?\[]", pat, maxsplit=1)[0]
        base = prefix.rsplit("/", 1)[0] or "/" if "/" in prefix else "."
        if self._hit(self._abs(base), False):
            raise Deny(f"{what}的通配符 {pat} 落在锁定/受保护路径里。")
        ap = self._abs(pat)
        if self.remote:
            rel = ap[len(self.rroot) + 1:] if ap.startswith(self.rroot + "/") else None
        else:
            rel = locks.rel_of(self.root, ap)
        if rel is None:
            # 项目外的通配符（../*、~/.cl*）：看能不能匹配到项目目录或受保护位置
            pp = [locks.key(x) for x in ap.replace("\\", "/").split("/")]
            for b in [] if self.remote else [self.root, *locks.outside_protected()]:
                bp = [locks.key(x) for x in Path(os.path.abspath(b)).as_posix().split("/")]
                if all(fnmatch.fnmatch(a, q) for a, q in zip(bp, pp)):
                    raise Deny(f"{what}的通配符 {pat} 可能匹配到受保护位置 {b}。")
            return
        if not self.remote and rel.split("/")[0] not in NOT_CODE_DIRS:
            self.wrote_code = True
        pp = [locks.key(x) for x in rel.split("/")]
        for lp in [*locks.locked_paths(self.root), *locks.ALWAYS_PROTECTED]:
            if lp.startswith(".") and not pp[0].startswith("."):
                continue                                     # shell 的 * 不匹配点开头的名字
            # 逐段匹配：能匹配到锁定路径本身、它的祖先目录，或它里面的内容
            if all(fnmatch.fnmatch(locks.key(a), b) for a, b in zip(lp.split("/"), pp)):
                raise Deny(f"{what}的通配符 {pat} 可能匹配到锁定/受保护路径 {lp}。")

    # ---------- 命令 ----------
    def check_command(self, command: str, depth: int = 0, pwsh: bool = False):
        if depth > 5:
            raise Deny("命令嵌套层数过多，无法分析。")
        try:
            items = shell_lex.parse(command, pwsh)
        except shell_lex.LexError as e:
            raise Deny(f"命令无法解析（{e}），保守拒绝。请检查引号和括号后重试。")
        if pwsh and PS_DOTNET_WRITE.search(command):
            self._code_text(command, "PowerShell .NET 写文件")
        stack = []
        for it in items:
            if it == "(":
                stack.append(self._state())
            elif it == ")":
                if stack:
                    self._restore(stack.pop())
            elif it in ("{", "}"):
                self.block = max(0, self.block + (1 if it == "{" else -1))
            else:
                opens = closes = 0
                if not pwsh:                                 # 开头连续的保留字：then if …、! if …、time for …
                    for w in it.words:
                        if w.quoted or w.text not in KEYWORDS | BLOCK_OPEN | BLOCK_CLOSE:
                            break
                        opens += w.text in BLOCK_OPEN
                        closes += w.text in BLOCK_CLOSE
                self.block += opens
                self._command(it, depth, pwsh)
                self.block = max(0, self.block - closes)

    def _sub(self, command: str, depth: int, pwsh: bool):
        """在子 shell 里检查：目录变化不影响外层。"""
        saved = self._state()
        try:
            self.check_command(command, depth + 1, pwsh)
        finally:
            self._restore(saved)

    def _command(self, c: shell_lex.Command, depth: int, pwsh: bool):
        for w in [*c.words, *[r[1] for r in c.redirects if r[1]]]:
            for s in w.subs:
                self._sub(s, depth, pwsh)
        for h in c.heredocs:
            if h.get("expand"):
                try:
                    subs = shell_lex.expansions(h.get("body", ""))
                except shell_lex.LexError as e:
                    raise Deny(f"heredoc 里的命令替换无法解析（{e}）。不需要展开时请写成 <<'EOF'。")
                for s in subs:
                    self._sub(s, depth, False)
        for op, w in c.redirects:
            if w is None or op in {"<", "<&", "<<<"} or (op == ">&" and re.fullmatch(r"\d+|-", w.text)):
                continue
            self.target(w, ancestors=False, what="重定向写入")
        words = list(c.words)
        if pwsh and len(words) >= 2 and words[0].text.startswith("$") and words[1].text in {"=", "+="}:
            words = words[2:]
        words, via_xargs, cdir = self._strip(words)
        if not words:
            return
        name = _cmd_name(words[0].text)
        if via_xargs and (name in WRITE_CMDS or name in SHELLS):
            raise Deny(f"xargs {name} 的目标来自管道，hook 无法检查。请直接写明要处理的路径。")
        self.piped = pwsh and c.after_pipe
        before = self._state()
        # && / || 后面，或 if/then/else/do 里的 cd 不一定执行
        self.cond = c.after_cond or self.block > 0 or (bool(c.words) and not c.words[0].quoted and
                                                       c.words[0].text in {"then", "else", "elif", "do"})
        if cdir is not None:                                 # env -C 目录 / conda run --cwd 目录
            self._cd("cd", [cdir])
        if name in CD_CMDS or name in POPD_CMDS:
            self._dispatch(name, words[1:], c, depth, pwsh)  # 自己处理所有候选状态
        else:
            self._each_cwd(lambda: self._dispatch(name, words[1:], c, depth, pwsh))
        if cdir is not None or (not pwsh and (c.after_pipe or c.to_pipe)):
            self._restore(before)                            # bash 管道里的 cd 只在子 shell 里生效

    def _each_cwd(self, fn):
        """前面的 cd 不一定生效时，把命令放在每个可能的目录下各检查一遍：git -C、cp 的目标是不是目录、
        python 内联代码的相对路径等都依赖当前目录，统一在这里展开，不必每处检查自己遍历候选目录。"""
        if not self.alts:
            return fn()
        st = self._state()
        try:
            for cwd, prev, dirs in [(st[0], st[1], tuple(st[2])), *st[3]]:
                self.cwd, self.prev, self.dirs, self.alts = cwd, prev, list(dirs), []
                fn()
        finally:
            self._restore(st)

    @staticmethod
    def _strip(words: list[Word]) -> tuple[list[Word], bool, Word | None]:
        """去掉控制关键字、环境变量赋值和包装命令。返回 (剩余词, 是否经过 xargs, 包装命令指定的工作目录)。"""
        via_xargs, cdir = False, None

        def drop_opts(ws, vals):
            nonlocal cdir
            while ws and ws[0].text.startswith("-"):
                m = re.match(r"(--chdir|--cwd|--directory)=(.*)", ws[0].text)
                if m:
                    cdir = Word(m.group(2), ws[0].var)
                elif ws[0].text in {"-C", "--chdir", "--cwd", "--directory"} and len(ws) > 1:
                    cdir = ws[1]
                ws = ws[2 if ws[0].text in vals else 1:]
            return ws
        while words:
            t = words[0].text
            n = _cmd_name(t)
            if (not words[0].quoted and t in KEYWORDS) or re.match(r"[A-Za-z_]\w*\+?=", t):
                words = words[1:]
            elif n in WRAPPERS:
                via_xargs = via_xargs or n == "xargs"
                words = drop_opts(words[1:], WRAPPERS[n])
                if n == "timeout":
                    words = words[1:]
            elif n in {"conda", "mamba"} and len(words) > 1 and words[1].text == "run":
                words = drop_opts(words[2:], {"-n", "-p", "--name", "--prefix", "--cwd"})
            elif n == "uv" and len(words) > 1 and words[1].text == "run":
                words = drop_opts(words[2:], {"--with", "--python", "-p", "--directory"})
            else:
                break
        return words, via_xargs, cdir

    def _dispatch(self, name: str, rest: list[Word], c, depth: int, pwsh: bool):
        texts = [w.text for w in rest]
        if name in CD_CMDS:
            self._cd(name, rest)
        elif name in POPD_CMDS:
            self._dirop(self._popd1)
        elif name == "ar":
            self._ar(texts)
        elif name == "git":
            self.uses_git = True
            self._git(rest)
        elif PY_INTERP.match(name):
            self._py_cmd(rest, c, depth)
        elif name in OTHER_INTERP:
            self._interp(name, rest, c)
        elif name in SHELLS:
            for j, t in enumerate(texts):
                if re.fullmatch(r"-[a-zA-Z]*c", t) and j + 1 < len(rest):
                    self._sub(texts[j + 1], depth, False)
                    return
            args = [t for j, t in enumerate(texts) if not (j and re.fullmatch(r"-[a-zA-Z]*o", texts[j - 1]))]
            if "-s" in args or all(t.startswith("-") for t in args):     # bash -euo pipefail <<EOF
                for h in c.heredocs:
                    self._sub(h.get("body", ""), depth, False)
        elif name == "cmd":
            for j, t in enumerate(texts):
                if t.lower() in {"/c", "/k", "//c", "//k"}:
                    self._sub(" ".join(texts[j + 1:]).replace("\\", "/"), depth, False)
                    return
        elif name in PWSH:
            self._pwsh(texts, depth)
        elif name in {"eval", "iex", "invoke-expression"}:
            self.check_command(" ".join(texts), depth + 1, pwsh)
        elif name == "find":
            self._find(rest, depth, pwsh)
        elif name in FORMATTERS or name in OTHER_FORMATTERS:
            self._formatter(name, rest)
        else:
            self._writes(name, rest)

    def _dirop(self, fn):
        """对每个可能的目录状态 (cwd, prev, 目录栈) 执行一次目录命令。这次命令可能没执行（&&/||、if/for 块里）
        或可能失败（本地目录不存在：bash 留在原目录继续往下跑）时，原状态也保留为候选。
        候选太多就按"目录不确定"处理（之后相对路径写入一律拒绝）。"""
        cond = getattr(self, "cond", False)
        out = []
        for st in [(self.cwd, self.prev, tuple(self.dirs))] + self.alts:
            self.cwd, self.prev, self.dirs = st[0], st[1], list(st[2])
            may_fail = fn()
            out.append((self.cwd, self.prev, tuple(self.dirs)))
            if cond or may_fail:
                out.append(st)
        out = list(dict.fromkeys(out))
        if len(out) > MAX_STATES:
            out = [(None, None, ())]
        self.cwd, self.prev, self.dirs = out[0][0], out[0][1], list(out[0][2])
        self.alts = out[1:]

    def _popd1(self) -> bool:
        if not self.dirs:                                    # 栈空：bash 报错，留在原地
            return True
        self.prev, self.cwd = self.cwd, self.dirs.pop()
        return False

    def _cd1(self, name: str, dest) -> bool:
        old = self.cwd
        if name == "pushd" and dest is None:                 # 无参数 pushd：和栈顶交换
            if not self.dirs:
                return True
            self.cwd, self.dirs[-1] = self.dirs[-1], self.cwd
            self.prev = old
            return False
        if name in {"pushd", "push-location"}:
            self.dirs.append(old)
        self._cd_to(name, dest)
        self.prev = old
        new = self.cwd
        return not self.remote and new is not None and dest is not None and dest.text != "-" and not os.path.isdir(new)

    def _cd(self, name: str, rest: list[Word]):
        dest = next((w for w in rest if not w.text.startswith("-") or w.text == "-"), None)
        self._dirop(lambda: self._cd1(name, dest))

    def _cd_to(self, name: str, dest):
        old = self.cwd
        if dest is None:
            if name not in {"pushd", "push-location", "set-location", "sl"}:
                self.cwd = self._abs("~")
        elif dest.text == "-":
            self.cwd = self.prev
        else:
            p = dest.text
            m = ENV_PREFIX.match(p) if dest.var else None
            var = next((g for g in m.groups() if g), "").upper() if m else ""
            if var in SAFE_ENV and os.environ.get(var) and not self.remote:
                p = os.environ[var] + p[m.end():]
            known = not (dest.var and re.search(r"[$`]", p)) and \
                (old is not None or re.match(r"^(/|~|[A-Za-z]:[\\/])", p))
            self.cwd = self._abs(p) if known else None
            if self.remote and self.rroot == "/@project" and self.cwd and not self.cwd.startswith("/@project"):
                self.rroot = self.cwd

    def _need_path(self, name: str, ws: list):
        if self.piped and not ws:
            raise Deny(f"{name} 的路径来自管道，hook 无法检查。请直接写明要处理的路径，例如 {name} -Path runs/old/*。")

    def _ar(self, texts: list[str]):
        for k, label in HUMAN_ONLY.items():
            if k in texts:
                raise Deny(f"「{label}」只能由人在自己的终端里执行，agent 不能运行 ar {k}。")
        if "exempt" in texts and ({"add", "remove"} & set(texts)):
            from . import session
            action = "add" if "add" in texts else "remove"
            targets = [t for t in texts if session.UUID_RE.fullmatch(t)]
            if not (len(targets) == 1 and session.has_grant(self.root, action, targets[0])):
                raise Deny("「豁免会话」需要用户本人授权：用户在对话里亲口说「豁免 <会话编号>」（取消则说「取消豁免 <会话编号>」）"
                           "或「豁免这个对话」后 30 分钟内可由 agent 执行一次；否则只能由人在自己的终端里执行 ar exempt add/remove。"
                           "agy 里一个新对话的第一句话不算数（agent 自己也能开新对话说第一句）：请用户再说一遍。")

    def _writes(self, name: str, rest: list[Word]):
        def each(ws, ancestors, what=name):
            for w in ws:
                self.target(w, ancestors=ancestors, what=what)

        if name in REMOVE:
            pos, o = _split(rest, PS_VALUE_OPTS)
            if name in {"del", "erase", "rd", "rmdir"}:
                pos = [w for w in pos if not re.fullmatch(r"/[a-zA-Z]", w.text)]
            ws = pos + o.get("-path", []) + o.get("-literalpath", [])
            self._need_path(name, ws)
            each(ws, True)
        elif name in ATTR:
            pos, o = _split(rest, {"--reference"})
            recursive = any(k == "--recursive" or re.fullmatch(r"-\w*[rR]\w*", k) for k in o)
            each(pos[0 if "--reference" in o else 1:], recursive)
        elif name in PLAIN_WRITE:
            pos, o = _split(rest, {"-d", "-t", "-r", "-s", "-m", "-FilePath", "-LiteralPath", "-Path"})
            each(pos + o.get("-filepath", []) + o.get("-literalpath", []) + o.get("-path", []), False)
        elif name in LINK:
            # 给锁定文件建别名后就能从别名改它，所以来源和目标都检查
            ws = [w for w in _split(rest)[0] if not re.fullmatch(r"/[a-zA-Z]", w.text)]
            each(ws, False)
            if name == "ln" and len(ws) > 1 and not any(w.var for w in ws):
                # ln -s 的相对来源是相对"链接所在目录"的
                d = ws[-1].text if os.path.isdir(self._abs(ws[-1].text)) else posixpath.dirname(ws[-1].text)
                each([Word(posixpath.join(d, w.text)) for w in ws[:-1]], False)
        elif name in COPY or name in MOVE:
            self._copy_move(name, rest)
        elif name in PS_FIRST_PATH:
            pos, o = _split(rest, PS_VALUE_OPTS)
            paths = o.get("-path", []) + o.get("-literalpath", []) + o.get("-filepath", [])
            if not paths:
                n = 1
                while n < len(pos) and pos[n].listed:        # 位置参数也可以是数组 a,b
                    n += 1
                paths = pos[:n]
            self._need_path(name, paths)
            if o.get("-name") and name in {"new-item", "ni"}:
                base = paths[0] if paths else Word(".")
                leaf = o["-name"][0]
                paths = [Word(f"{base.text}/{leaf.text}", base.var or leaf.var)]
            each(paths + (o.get("-target", []) if name in {"new-item", "ni"} else []), False)
        elif name == "sed":
            pos, o = _split(rest, {"-e", "-f", "--expression", "--file", "-l"})
            if any(re.match(r"--in-place", w.text) or re.match(r"-[nErsuz]*i", w.text) for w in rest):
                has_script = any(k in o for k in ("-e", "-f", "--expression", "--file"))
                each(pos if has_script else pos[1:], False, "sed 原地修改")
        elif name == "dd":
            each([Word(w.text[3:], w.var) for w in rest if w.text.startswith("of=")], False, "dd 写入")
        elif name == "patch":
            rest = _expand_short(name, rest)
            pos, o = _split(rest, {"-p", "-i", "-d", "-F", "-o", "-r", "-B", "-D", "-V", "-Y", "-z", "-g",
                                   "--input", "--directory", "--output"})
            if "--dry-run" in o:
                return
            into = (o.get("-d") or o.get("--directory") or [None])[0]
            outs = o.get("-o", []) + o.get("--output", [])
            if outs:                                         # -o 的相对路径是相对 -d 目录的
                each([Word(f"{into.text}/{w.text}", into.var or w.var) if into is not None and
                      not re.match(r"^(/|~|[A-Za-z]:[\\/])", w.text) else w for w in outs], False)
                return
            if into is not None and pos:
                pos = [Word(f"{into.text}/{pos[0].text}", into.var or pos[0].var)]
            if not pos:
                raise Deny("patch 没有指定目标文件，会按补丁内容改动任意文件。请用 Edit 工具或写明目标文件。")
            each(pos[:1], False)
        else:
            flags = {"curl": {"-o", "--output", "--output-dir"},
                     "wget": {"-O", "--output-document", "-P", "--directory-prefix", "-o", "--output-file",
                              "-a", "--append-output"},
                     "iwr": {"-OutFile"}, "invoke-webrequest": {"-OutFile"}}.get(name)
            rest = _expand_short(name, rest)                 # -sLo FILE、-qO FILE、-oFILE 拆开
            if flags:
                pos, o = _split(rest, flags | ({"-d", "-H", "-u", "-x", "-X", "-A", "-e", "-T", "-K", "-b", "-c",
                                                "-D", "-F", "-r", "-m", "-w", "-E", "-C", "-Q", "-t", "-U", "-z",
                                                "-y", "-Y"} if name == "curl" else set()))
                d = next(iter(o.get("--output-dir", []) + o.get("-P", []) + o.get("--directory-prefix", [])), Word("."))
                outk = {f.lower() for f in flags} - {"--output-dir", "-p", "--directory-prefix"}   # _split 的键是小写
                outs = [w for k, ws in o.items() if k.lower() in outk for w in ws]
                if name == "curl" and o.get("--output-dir"):     # curl 的相对 -o 落在 --output-dir 里
                    outs = [w if re.match(r"^(/|~|[A-Za-z]:[\\/])", w.text) else
                            Word(f"{d.text.rstrip('/')}/{w.text}", d.var or w.var) for w in outs]
                each(outs, False, f"{name} 写文件")
                urls = [w for w in pos if re.match(r"^[a-z]+://", w.text, re.I)]
                names = {"curl": {"-O", "--remote-name", "--remote-name-all"}}.get(name, set())
                # 不指定输出文件时，下载到"目录/URL 里的文件名"
                if (name == "wget" and not ({"-O", "--output-document"} & set(o))) or (names & set(o)):
                    for u in urls:
                        leaf = u.text.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "index.html"
                        each([Word(f"{d.text.rstrip('/')}/{leaf}", d.var or u.var)], False, f"{name} 下载")
                    if not urls:
                        each([d], True, f"{name} 下载")
            elif name == "tar":
                self._tar(rest)
            elif name == "unzip":
                _, o = _split(rest, {"-d", "-x", "-P"})
                if not {"-l", "-t", "-p", "-v", "-z", "-Z"} & set(o):
                    each(o.get("-d") or [Word(".")], True, "unzip 解压（请用 -d 指定单独的目录）")

    def _tar(self, rest: list[Word]):
        """解包会写目标目录，打包只写归档文件。"""
        mode, files, dirs, i = "", [], [], 0
        while i < len(rest):
            t = rest[i].text
            long = re.match(r"--(file|directory)(?:=(.*))?$", t, re.S)
            if long:
                w = Word(long[2], rest[i].var) if long[2] is not None else (rest[i + 1] if i + 1 < len(rest) else None)
                i += long[2] is None
                if w is not None:
                    (files if long[1] == "file" else dirs).append(w)
            elif t.startswith("--"):
                mode += {"--extract": "x", "--get": "x", "--create": "c", "--append": "r", "--update": "u"}.get(t, "")
            elif t.startswith("-") and not t.startswith("--") and len(t) > 1:
                # 短选项簇按 getopt：f/C 后面还有字符就是紧贴的值（-cfeval/x），否则取下一个参数
                body = t[1:]
                for k, ch in enumerate(body):
                    if ch in TAR_VALUE:                      # 带值的字母（f、C、b、T…）：簇里剩下的或下一个参数是它的值
                        v = Word(body[k + 1:], rest[i].var) if body[k + 1:] else (rest[i + 1] if i + 1 < len(rest) else None)
                        i += not body[k + 1:]
                        if v is not None and ch in "fC":
                            (files if ch == "f" else dirs).append(v)
                        break
                    mode += ch
            elif i == 0 and re.fullmatch(r"[A-Za-z]+", t):
                # 老式写法 tar cfC 归档 目录：每个要值的字母依次取后面的参数
                mode += t
                for ch in t:
                    if ch in TAR_VALUE and i + 1 < len(rest):  # tar cbf 20 归档：b 取 20，f 取归档名
                        if ch in "fC":
                            (files if ch == "f" else dirs).append(rest[i + 1])
                        i += 1
            i += 1
        if "x" in mode:
            for w in dirs or [Word(".")]:
                self.target(w, ancestors=True, what="tar 解包（请用 -C 指定单独的目录）")
        elif set(mode) & set("cru"):
            for w in files:
                self.target(w, ancestors=False, what="tar 打包")

    def _copy_move(self, name: str, rest: list[Word]):
        pos, o = _split(rest, PS_VALUE_OPTS | {"-t", "--target-directory", "-e", "--exclude", "--include"})
        if name in {"xcopy", "robocopy", "copy", "move", "ren"}:
            pos = [w for w in pos if not re.fullmatch(r"/[A-Za-z][\w:]*", w.text)]
        srcs = o.get("-path", []) + o.get("-literalpath", [])
        into = o.get("-t", []) + o.get("--target-directory", [])
        dst = next(iter(into + o.get("-destination", []) + o.get("-newname", [])), None)
        if dst is not None:
            srcs = srcs + pos
        elif name == "robocopy" and len(pos) > 1:            # robocopy 源目录 目标目录 [文件名...]
            srcs, dst = pos[:1], pos[1]
        elif len(pos) + len(srcs) > 1:
            srcs, dst = srcs + pos[:-1], pos[-1]
        else:
            srcs = srcs + pos
        if name in MOVE or "--remove-source-files" in o:
            self._need_path(name, srcs if dst is not None else [])
            for w in srcs:
                self.target(w, ancestors=True, what=name)
        if dst is None:
            return
        if name in {"rsync", "scp"} and re.match(r"^[^/\\:]{2,}:", dst.text):
            return                                           # 目标在远端机器，由远端校验负责
        if name in RENAME and srcs and not re.search(r"[/\\]", dst.text):
            parent = srcs[0].text.replace("\\", "/").rpartition("/")[0]
            dst = Word(f"{parent}/{dst.text}" if parent else dst.text, dst.var or srcs[0].var)
        self.target(dst, ancestors=self.piped and not srcs, what=name)
        if dst.var or dst.glob:
            return
        # 目标是目录时，真正被写的是"目录/来源文件名"
        d = dst.text.replace("\\", "/")
        if not (into or len(srcs) > 1 or d.endswith("/") or d in {".", ".."} or self.remote or
                os.path.isdir(self._abs(d))):
            return
        for s in srcs:
            st = s.text.replace("\\", "/")
            base = st.rstrip("/").rsplit("/", 1)[-1]
            contents = base in {".", "..", ""} or name in {"robocopy", "xcopy"} or (name == "rsync" and st.endswith("/"))
            if contents or s.var:
                self.target(dst, ancestors=True, what=f"{name}（来源内容会落进目标目录）")
            else:
                self.target(Word(f"{d.rstrip('/')}/{base}", glob=s.glob), ancestors=True, what=name)

    def _find(self, rest: list[Word], depth: int = 0, pwsh: bool = False):
        texts = [w.text for w in rest]
        starts = []
        for w in rest:
            if w.text.startswith("-") or w.text in {"(", "!"}:
                break
            starts.append(w)
        writes = "-delete" in texts
        for k, t in enumerate(texts):                        # 每一段 -exec 都要看，不只第一段
            if t in {"-exec", "-execdir", "-ok", "-okdir"}:
                seg = rest[k + 1:]
                end = next((j for j, w in enumerate(seg) if w.text in {";", "+"}), len(seg))
                inner, _, _ = self._strip(seg[:end])
                n = _cmd_name(inner[0].text) if inner else ""
                if n == "sed":
                    writes |= any(w.text.startswith(("-i", "--in-place")) for w in inner)
                else:
                    writes |= n in WRITE_CMDS or n in SHELLS or n in OTHER_INTERP or \
                        bool(PY_INTERP.match(n) and any(w.text == "-c" for w in inner))
                if inner:
                    # 内层命令自己写的路径（-exec rm -rf eval \;）也要查；{} 换成起始目录
                    first = (starts or [Word(".")])[0]
                    ws = [Word(first.text, first.var) if w.text == "{}" else w for w in inner]
                    saved = self._state()
                    try:
                        self._dispatch(n, ws[1:], shell_lex.Command(words=ws), depth, pwsh)
                    finally:
                        self._restore(saved)
        if writes:
            for w in starts or [Word(".")]:
                self.target(w, ancestors=True, what="find 批量写/删（请限定到具体目录，例如 find runs/old ...）")

    def _formatter(self, name: str, rest: list[Word]):
        texts = {w.text for w in rest}
        pos = _split(rest, {"-l", "--line-length", "--config", "--profile", "--select", "--ignore", "-t"})[0]
        if name in FORMATTERS:
            writes = not FORMATTERS[name] & texts
        elif name == "ruff":
            sub = pos[0].text if pos else ""
            writes = (sub == "format" and not {"--check", "--diff"} & texts) or "--fix" in texts
            pos = pos[1:]
        else:
            writes = bool({"-i", "--in-place"} & texts)
        if writes:
            self.wrote_code = self.wrote_code or not self.remote
            for w in pos or [Word(".")]:
                self.target(w, ancestors=True, what=f"{name} 原地格式化（请限定到 src 等具体目录）")

    # ---------- git ----------
    def _git(self, rest: list[Word]):
        saved, i = self.cwd, 0
        try:
            while i < len(rest) and rest[i].text.startswith("-"):
                if rest[i].text == "-C" and i + 1 < len(rest):
                    self.cwd = None if rest[i + 1].var else self._abs(rest[i + 1].text)
                if rest[i].text.startswith("--work-tree"):
                    raise Deny("git --work-tree 会把文件写到别的目录，hook 无法判断目标。请 cd 到那个目录再执行。")
                i += 2 if rest[i].text in GIT_VALUE_OPTS else 1
            if i < len(rest):
                self._git_sub(rest[i].text, rest[i + 1:])
        finally:
            self.cwd = saved

    def _git_sub(self, sub: str, args: list[Word]):
        hint = "回滚实验代码请用带路径的写法，例如 git checkout <提交> -- src configs"
        texts = [a.text for a in args]
        pos = [a for a in args if not a.text.startswith("-")]
        if sub == "clean":
            if any(t == "--dry-run" or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", t) for t in texts):
                return
            raise Deny("git clean 可能删除锁定内容。请用 rm 写明要删的路径。")
        if sub == "worktree" and texts[:1] == ["list"]:
            return
        if sub in GIT_ALWAYS_DENY or sub == "worktree":
            raise Deny(f"git {sub} 可能改动整个工作区（包括锁定文件）。{hint}")
        if sub == "reset" and {"--hard", "--merge", "--keep"} & set(texts):
            raise Deny(f"git reset {' '.join(texts)} 会改动整个工作区。{hint}")
        if sub == "stash" and not (texts and texts[0] in {"list", "show"}):
            raise Deny(f"git stash 会改动整个工作区。{hint}")
        if sub == "apply" and not {"--check", "--stat", "--numstat"} & set(texts):
            raise Deny("git apply 会按补丁改动任意文件。请用 Edit 工具修改。")
        if sub == "switch" or (sub == "checkout" and "--" not in texts):
            if {"-b", "-B", "-c", "-C", "--create", "--orphan"} & set(texts):
                if len(pos) <= 1 and "--orphan" not in texts:
                    return                                   # 从当前提交新建分支：不改文件
                raise Deny(f"git {sub} 从别的提交新建分支会改动整个工作区。{hint}")
            if sub == "switch" or not pos:
                raise Deny(f"git {sub} 会切换分支并改动整个工作区。{hint}")
            if len(pos) == 1 and not os.path.exists(self._abs(pos[0].text)):
                raise Deny(f"git checkout {pos[0].text} 会切换分支并改动整个工作区。{hint}")
            for p in pos[1:] or pos:
                self._git_path(p)
        elif sub in {"checkout", "restore"}:
            if sub == "restore" and {"--staged", "-S"} & set(texts) and not {"--worktree", "-W"} & set(texts):
                return                                       # 只动暂存区
            paths = args[texts.index("--") + 1:] if "--" in texts else pos
            if not paths:
                raise Deny(f"git {sub} 没有限定路径。{hint}")
            for p in paths:
                self._git_path(p)
        elif sub in {"rm", "mv"} and "--cached" not in texts:
            for p in pos:
                self.target(p, ancestors=True, what=f"git {sub}")

    def _git_path(self, p: Word):
        if p.text.startswith(":") or p.text in {".", "./"}:
            raise Deny(f"git 路径 {p.text} 覆盖范围太大或无法判断。请只写要恢复的具体目录，例如 src configs。")
        self.target(p, ancestors=True, what="git 恢复")

    # ---------- 内联代码 ----------
    def _py_cmd(self, rest: list[Word], c, depth: int):
        texts = [w.text for w in rest]
        j = 0
        while j < len(texts) and texts[j].startswith("-") and texts[j] != "-":
            t = texts[j]
            if t in {"-W", "-X"}:
                j += 2
                continue
            if t == "-m":
                mod = texts[j + 1] if j + 1 < len(texts) else ""
                if mod == "ar" or mod.startswith("ar."):
                    self._ar(texts[j + 2:])
                elif mod in FORMATTERS or mod in OTHER_FORMATTERS:
                    self._formatter(mod, rest[j + 2:])
                return
            m = re.match(r"-[a-zA-Z]*?c(.*)$", t, re.S) if not t.startswith("--") else None
            if m:
                self._python(m.group(1) or "".join(texts[j + 1:j + 2]), "Python 内联代码", depth)
                return
            j += 1
        if j >= len(texts) or texts[j] == "-":                # 从标准输入读代码
            for h in c.heredocs:
                self._python(h.get("body", ""), "Python heredoc", depth)

    def _interp(self, name: str, rest: list[Word], c):
        texts = [w.text for w in rest]
        if name == "perl" and any(re.match(r"-[a-zA-Z0]*i", t) for t in texts):
            script_next, files = False, []
            for w in rest:                                   # -pi -e '脚本' 文件 / -pie '脚本' 文件
                if script_next:
                    script_next = False
                elif w.text.startswith("-"):
                    script_next = bool(re.fullmatch(r"-\w*[eE]", w.text))
                else:
                    files.append(w)
            for w in files:
                self.target(w, ancestors=False, what="perl 原地修改")
        flags = {"node": {"-e", "--eval", "-p", "--print"}, "deno": {"eval"}, "bun": {"-e", "--eval"}}.get(
            name, {"-e", "-E", "-ne", "-pe"})
        for j, t in enumerate(texts):
            if t in flags and j + 1 < len(texts):
                self._code_text(texts[j + 1], f"{name} 内联代码")
                return
        if all(t.startswith("-") for t in texts):
            for h in c.heredocs:
                self._code_text(h.get("body", ""), f"{name} heredoc")

    def _python(self, code: str, what: str, depth: int):
        """用 ast 找出写文件的调用，检查它们的路径参数；路径不是字面量时退回文本匹配。"""
        if HUMAN_ONLY_CODE.search(code):
            raise Deny("代码调用了只能由人执行的函数（解锁 / 批准 / 重建见证）。")
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError):
            self._code_text(code, what)
            return
        unknown = False
        # 只赋值过一次的名字按它的值算；import 的别名还原成模块名
        stores: dict = {}
        values, alias, funcs = {}, {}, {}
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                stores[n.id] = stores.get(n.id, 0) + 1
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                values[n.targets[0].id] = n.value
            elif isinstance(n, ast.Import):
                alias.update({a.asname or a.name: a.name for a in n.names})
            elif isinstance(n, ast.ImportFrom) and n.module in {"os", "shutil", "subprocess"}:
                funcs.update({a.asname or a.name: (n.module, a.name) for a in n.names})

        def part(n, seen=()):
            """拼路径用：定不下来的部分写成 $x，交给"变量前目录是否安全"的规则判断。"""
            v = lit(n, seen)
            return "$x" if v is None else v

        def lit(n, seen=()):
            if isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes)):
                return n.value if isinstance(n.value, str) else n.value.decode("utf-8", "replace")
            if isinstance(n, ast.Name) and stores.get(n.id) == 1 and n.id in values and n.id not in seen:
                return lit(values[n.id], (*seen, n.id))
            if isinstance(n, ast.JoinedStr):
                return "".join(part(v.value if isinstance(v, ast.FormattedValue) else v, seen) for v in n.values)
            if isinstance(n, ast.Call):
                f = getattr(n.func, "id", getattr(n.func, "attr", ""))
                own = getattr(n.func, "value", None)
                if f in {"Path", "PurePath"} or (f == "join" and getattr(own, "attr", getattr(own, "id", "")) == "path"):
                    return "/".join(part(a, seen) for a in n.args) or None
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
                return f"{part(n.left, seen)}/{part(n.right, seen)}"
            return None

        bases = [self.cwd]                                   # os.chdir 之后相对路径可能落在新目录

        def hit(node, ancestors=False, soft=False):
            nonlocal unknown
            p = lit(node) if node is not None else None
            if p is None or ("$" in p and "/" not in p.split("$")[0]):
                unknown = unknown or not soft
                return
            saved = self.cwd
            try:
                for b in bases:
                    self.cwd = b
                    self.target(Word(p, var="$" in p), ancestors=ancestors, what=what)
            finally:
                self.cwd = saved

        def hit_into(src, dst):
            """dst 是已有目录时，真正写的是 dst/来源文件名。"""
            d, s = lit(dst) if dst is not None else None, lit(src) if src is not None else None
            if d is None or not (d.endswith(("/", "\\")) or (not self.remote and os.path.isdir(self._abs(d)))):
                hit(dst)
            elif s is None or "$" in d + s:
                hit(dst, True)
            else:
                name = s.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                self.target(f"{d.rstrip('/')}/{name}", ancestors=True, what=what)

        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and n.args and (getattr(n.func, "attr", "") == "chdir" or
                                                       funcs.get(getattr(n.func, "id", "")) == ("os", "chdir")):
                d = lit(n.args[0])
                if d is None or "$" in d:
                    unknown = True
                else:
                    bases.append(self._abs(d))
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            fn = n.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            owner = fn.value if isinstance(fn, ast.Attribute) else None
            oname = getattr(owner, "id", getattr(owner, "attr", "")) if owner is not None else ""
            oname = alias.get(oname, oname)
            if owner is None and attr in funcs:              # from os import remove
                oname, attr = funcs[attr]
            a0 = n.args[0] if n.args else None
            a1 = n.args[1] if len(n.args) > 1 else None
            kw = {k.arg: k.value for k in n.keywords}
            if attr == "open" and oname == "os":
                hit(a0)
            elif attr == "open":
                on_path = owner is not None and oname not in {"io", "codecs", "gzip", "bz2", "lzma", "tarfile"}
                mode = kw.get("mode", a0 if on_path else a1)
                m = lit(mode) if mode is not None else "r"
                m = re.split(r"[:|]", m)[0] if m and oname == "tarfile" else m
                if m is None and on_path:
                    continue                                 # Image.open(变量) 之类的读取
                if m is None or (re.fullmatch(r"[rwxabtU+]{1,4}", m) and re.search(r"[wax+]", m)):
                    hit(owner if on_path else (a0 if a0 is not None else kw.get("file")))
            elif oname == "os" and attr in {"remove", "unlink", "rmdir", "removedirs"}:
                hit(a0, True)
            elif oname == "os" and attr in {"truncate", "chmod", "mkdir", "makedirs"}:
                hit(a0)
            elif oname == "os" and attr in {"rename", "replace", "renames"} or (oname == "shutil" and attr == "move"):
                hit(a0, True)
                if oname == "shutil":
                    hit_into(a0, a1 if a1 is not None else kw.get("dst"))
                else:
                    hit(a1 if a1 is not None else kw.get("dst"))
            elif oname == "os" and attr in {"symlink", "link"}:
                hit(a0)
                hit(a1)
            elif attr == "rmtree":
                hit(a0, True)
            elif attr in {"copy", "copy2", "copyfile", "copytree"} and (oname == "shutil" or owner is None):
                dst = a1 if a1 is not None else kw.get("dst")
                if attr in {"copy", "copy2"}:
                    hit_into(a0 if a0 is not None else kw.get("src"), dst)
                else:
                    hit(dst, attr == "copytree")
            elif (oname == "os" and attr in {"system", "popen"}) or \
                    (oname == "subprocess" and attr in {"run", "call", "check_call", "check_output", "Popen"}):
                saved = self.cwd
                wd = lit(kw["cwd"]) if "cwd" in kw else ""
                try:
                    if "cwd" in kw:
                        self.cwd = self._abs(wd) if wd and "$" not in wd else None
                    if isinstance(a0, (ast.List, ast.Tuple)) and None not in [lit(x) for x in a0.elts]:
                        ws = [lit(x) for x in a0.elts]
                        self._command(shell_lex.Command(words=[Word(x, var="$" in x) for x in ws]), depth + 1, False)
                    elif a0 is not None and lit(a0) is not None:
                        self._sub(lit(a0), depth, False)
                    else:
                        unknown = True
                finally:
                    self.cwd = saved
            elif attr in {"to_csv", "to_json", "to_parquet", "to_pickle", "savefig", "savetxt", "savez", "savez_compressed"}:
                hit(a0, soft=True)
            elif attr == "save" and oname in {"np", "numpy", "torch"}:
                hit(a1 if oname == "torch" else a0, soft=True)
            elif attr == "ZipFile" and a1 is not None and re.match(r"[wax]", lit(a1) or ""):
                hit(a0)
            elif attr in {"extractall", "extract"}:          # 解压：不给目录就解到当前目录
                dst = kw.get("path", a0 if attr == "extractall" else a1)
                hit(dst if dst is not None else ast.Constant("."), True)
            elif attr in {"write_text", "write_bytes", "touch", "mkdir"} and owner is not None:
                hit(owner)
            elif attr in {"unlink", "rename", "replace", "rmdir", "symlink_to", "hardlink_to"} and owner is not None:
                if isinstance(owner, ast.Constant):
                    continue                                 # 'abc'.replace(...) 是字符串操作
                # 一个位置参数才是 Path.rename/replace；df.rename(columns=…)、s.replace(a, b) 不是
                if attr in {"rename", "replace"} and (len(n.args) != 1 or isinstance(a0, (ast.Dict, ast.List))):
                    continue
                hit(owner, True)
                if attr not in {"unlink", "rmdir"}:
                    hit(a0)
        if unknown:
            self._mentions(code, what)

    def _code_text(self, code: str, what: str):
        """无法精确分析的代码：同时出现写操作和受保护路径就拒绝。"""
        if HUMAN_ONLY_CODE.search(code):
            raise Deny("代码调用了只能由人执行的函数（解锁 / 批准 / 重建见证）。")
        if CODE_WRITE_RE.search(code):
            self._mentions(code, what)

    def _mentions(self, code: str, what: str):
        if self.cwd is not None and self._hit(self.cwd, False):
            raise Deny(f"{what}在锁定/受保护目录里执行写操作。")
        norm = code.replace("\\\\", "/").replace("\\", "/")
        for lp in [*locks.locked_paths(self.root), *locks.ALWAYS_PROTECTED]:
            pats = [r"(?<![\w./-])(?:\./)?" + re.escape(lp)]
            if not self.remote:
                pats.append(re.escape(f"{Path(os.path.abspath(self.root)).as_posix()}/{lp}"))
            if any(re.search(p + r"(?![\w-])", norm, re.IGNORECASE) for p in pats):
                raise Deny(f"{what}里有写操作，路径无法确定，同时又提到锁定/受保护路径 {lp}。"
                           f"请把写入路径写成字面量，或改用 Edit/Write 工具。")
        for base in locks.outside_protected():
            if Path(os.path.abspath(base)).as_posix().casefold() in norm.casefold():
                raise Deny(f"{what}涉及受保护位置 {base}。")

    def _pwsh(self, texts: list[str], depth: int):
        value_opts = ("-executionpolicy", "-ep", "-windowstyle", "-version", "-workingdirectory",
                      "-outputformat", "-inputformat")
        j = 0
        while j < len(texts):
            al = texts[j].lower()
            if not al.startswith("-") or len(al) == 1:
                if not al.endswith(".ps1"):
                    self._sub(" ".join(texts[j:]), depth, True)   # 省略 -Command 的写法
                return
            if al == "-ec" or (al != "-ep" and "-encodedcommand".startswith(al)):
                raise Deny("不允许使用 -EncodedCommand（内容无法检查）。")
            if "-command".startswith(al):
                self._sub(" ".join(texts[j + 1:]), depth, True)
                return
            if "-file".startswith(al):
                return
            j += 2 if any(v.startswith(al) for v in value_opts) else 1


# ---------------- 入口 ----------------
def resolve_root(cwd: str) -> Path:
    """优先用 Claude Code 提供的 CLAUDE_PROJECT_DIR（agent 改不了 hook 进程的环境变量），
    以 LOCKS.yaml 为锚。找不到就报错（hook 只装在项目里，找不到说明锚被破坏，要保守拒绝）。"""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        p = Path(env)
        if (p / locks.LOCKS_FILE).is_file():
            return p.resolve()
        raise ARError(f"项目目录 {env} 下没有 LOCKS.yaml（可能被移动或删除）")
    here = Path(cwd).resolve()
    found = [d for d in [here, *here.parents] if (d / locks.LOCKS_FILE).is_file() and (d / ".claude").is_dir()]
    return found[-1] if found else find_project_root(cwd)     # 取最外层，防止内层伪造


def _checkpoint(root: Path, msg: str, keep_head: bool = False) -> str | None:
    """用户要求：改代码前先 git commit。提交不了就拒绝这次修改，并说明原因。"""
    from . import project
    try:
        (project.git_backup if keep_head else project.git_checkpoint)(root, msg)
    except (ARError, OSError) as e:
        return f"改代码前必须先提交 git 检查点，但提交失败：{e}。请先解决这个问题再改代码。"
    return None


def decide(payload: dict) -> str | None:
    """返回拒绝理由；None 表示放行。"""
    tool = payload.get("tool_name") or ""
    tin = payload.get("tool_input")
    cwd = payload.get("cwd") or os.getcwd()
    if not isinstance(tin, dict):
        return "hook 收到的 tool_input 格式异常，保守拒绝。"
    root = resolve_root(cwd)
    from . import session, sync
    sid = payload.get("session_id")
    if tool in COMMAND_TOOLS and not os.environ.get("AR_REVIEWER") and re.search(
            r"\bar\s+(?:-p\s+\S+\s+)?(?:handoff\s+(?:new|ready|opened|launch|resume)|wait|watch|selfcheck)\b", str(tin.get("command") or "")):
        session.note(root, payload)           # 记下会话编号和原始聊天记录位置，交接时用
    if session.is_exempt(root, sid):          # 人用 ar exempt add 豁免的会话（做法 B）
        return None
    retired = session.retired_reason(root, sid)
    if retired:                               # 已交接的旧会话：一律停手，只许看新会话的情况、再开一次、发消息叫醒它
        again = tool in COMMAND_TOOLS and AGAIN_CMD.fullmatch(str(tin.get("command") or ""))
        if again or not TELL_TOOL.fullmatch(tool):
            return None if again else retired
    from .session import UUID_RE
    blob = json.dumps(tin, ensure_ascii=False)
    if tool in COMMAND_TOOLS and AS_USER.search(blob):
        return "不能用 agentapi 的 --as-user 冒充用户说话。要给别的对话发消息，去掉 --as-user。"
    said = UUID_RE.search(blob) or (tool not in EDIT_TOOLS and session.SELF_EXEMPT.search(blob))
    if EXEMPT_WORD.search(blob) and said and not (
            tool in COMMAND_TOOLS and EXEMPT_CMD.fullmatch(str(tin.get("command") or ""))):
        # 豁免授权只认用户亲口说的话；agent 不能借定时任务、给会话发消息、claude "…" 等途径伪造这句话
        return ("不能在命令、定时任务或发给会话的消息里转述「豁免 <会话编号>」或「豁免这个对话」：豁免只认用户本人在对话里说的话。"
                "要执行豁免，只能单独运行 ar exempt add/remove <会话编号> --reason \"理由\"。")
    if tool in PROMPT_TOOLS or (tool.startswith("mcp__") and not REMOTE_TOOL.fullmatch(tool)):
        return None
    try:
        if tool in EDIT_TOOLS:
            fp = tin.get("file_path") or tin.get("notebook_path")
            if not fp:
                return f"{tool} 缺少目标路径，保守拒绝。"
            target = os.path.join(cwd, os.path.expanduser(fp))
            hit = locks.is_protected(root, target)
            if hit:
                return (f"{fp} 属于锁定/受保护路径 {hit}，agent 不能修改。"
                        f"需要改动请让人执行 ar unlock 并写明理由。")
            away = sync.inactive(root) if locks.rel_of(root, target) is not None else None
            if away:
                return away
            if Path(fp).suffix.lower() in CODE_EXT and locks.rel_of(root, target) is not None:
                return _checkpoint(root, f"checkpoint: 主力修改 {Path(fp).name} 前")
            return None
        if tool in COMMAND_TOOLS or bool(REMOTE_TOOL.fullmatch(tool)):
            cmd = tin.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                return f"{tool} 缺少 command，保守拒绝。"
            ck = Checker(root, cwd, remote=bool(REMOTE_TOOL.fullmatch(tool)))
            ck.check_command(cmd, pwsh=tool == "PowerShell")
            if tool != "PowerShell" and re.search(r"\\[\w.]", cmd):
                # 词法器把 a\b 当成 Windows 路径 a/b；真实 bash 会去掉反斜杠变成 ab（e\val → eval）。两种都查
                Checker(root, cwd, remote=bool(REMOTE_TOOL.fullmatch(tool))).check_command(
                    re.sub(r"\\(?=[\w.])", "", cmd), pwsh=False)
            if not ck.wrote_code:
                return None
            return sync.inactive(root) or _checkpoint(root, "checkpoint: 主力用命令改代码前", keep_head=ck.uses_git)
    except Deny as d:
        return f"{d} 如确需改动锁定内容，请让人执行 ar unlock 并写明理由。"
    return None


def utf8_streams() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main() -> int:
    utf8_streams()
    try:
        reason = decide(json.load(sys.stdin))
    except Exception as e:   # 任何异常都保守拒绝
        print(f"锁定 hook 出错，保守拒绝：{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
