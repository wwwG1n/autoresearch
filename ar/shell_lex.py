"""给 hook 用的轻量 shell 词法器：只求把命令正确切成"子命令 + 重定向 + heredoc"，不做求值。

支持 bash（默认）和 PowerShell（pwsh=True）。要点：
- 引号内的内容是字面量：引号里的 ; > # 不是运算符；单引号里的 $ 不是变量；
- 换行、; && || | & ( ) 以及 PowerShell 的 { } 切分子命令；
- # 注释、反斜杠/反引号续行、heredoc 正文单独取出（不当命令解析）；
- [[ ... ]] 和 (( ... )) 里的 > 不是重定向；
- $(...)、`...`、<(...) 里的命令收集到 Word.subs，由调用方递归检查。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

OPS = ["&>>", "<<<", "<<-", "&&", "||", "|&", ";;", ">>", ">|", ">&", "&>", "<<", "<&", "<>",
       ";", "|", "&", "(", ")", "<", ">", "\n"]
REDIRECT_OPS = {"&>>", "<<<", "<<-", ">>", ">|", ">&", "&>", "<<", "<&", "<>", "<", ">"}
CMD_START_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"}


class LexError(ValueError):
    pass


@dataclass
class Word:
    text: str = ""
    var: bool = False          # 含会被展开的 $ 或命令替换
    glob: bool = False         # 含引号外的通配符
    quoted: bool = False       # 有任何部分在引号里
    listed: bool = False       # PowerShell 数组 a,b 里逗号后面的元素
    subs: list = field(default_factory=list)   # 命令替换里的命令文本


@dataclass
class Op:
    text: str


@dataclass
class Command:
    words: list = field(default_factory=list)
    redirects: list = field(default_factory=list)   # [(op, Word|None)]
    heredocs: list = field(default_factory=list)    # 正文文本
    after_pipe: bool = False
    to_pipe: bool = False
    after_cond: bool = False     # 前面是 && 或 ||：这条命令不一定执行


HEREDOC_RE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([^\s;&|<>()]+))")


def expansions(body: str) -> list:
    """没加引号的 heredoc 正文里会被执行的 $(...) 和反引号命令。"""
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
        elif body.startswith("$(", i):
            j = _match_paren(body, i + 1, False)
            out += _arith_or_cmd(body[i + 2:j]) if body.startswith("$((", i) else [body[i + 2:j]]
            i = j + 1
        elif body[i] == "`":
            j = body.find("`", i + 1)
            if j < 0:
                raise LexError("反引号没有闭合")
            out.append(body[i + 1:j])
            i = j + 1
        else:
            i += 1
    return out


def _arith_or_cmd(inner: str) -> list:
    """$((…)) / ((…)) 的内容（含外层一对括号）。bash 5.2 实测：外层括号首尾配对时按算术求值，里面只有
    $(...)、反引号会执行；"$((rm x); (echo 1))" 这种外层括号提前闭合的，bash 回退成子 shell 并执行。"""
    if inner.startswith("(") and inner.endswith(")") and _match_paren(inner, 0, False) == len(inner) - 1:
        return _subs_in(inner[1:-1], procsub=False)      # 算术里 <( >( 是比较符加括号，bash 实测不执行
    return [inner]


def _brace_end(s: str, i: int) -> int:
    """${ 的配对 }；i 指向 $。跳过里面的引号、$(...) 和反引号。"""
    j, depth = i + 2, 1
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if s.startswith("$(", j):
            j = _match_paren(s, j + 1, False) + 1
            continue
        if c in "'`":
            k = s.find(c, j + 1)
            if k < 0:
                raise LexError("${ 里的引号没有闭合")
            j = k + 1
            continue
        if c == '"':                                   # 双引号里有 \" 转义和 $(...)
            j += 1
            while j < len(s) and s[j] != '"':
                if s[j] == "\\":
                    j += 2
                elif s.startswith("$(", j):
                    j = _match_paren(s, j + 1, False) + 1
                else:
                    j += 1
            if j >= len(s):
                raise LexError("${ 里的引号没有闭合")
            j += 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if not depth:
                return j
        j += 1
    raise LexError("${ 没有闭合")


def _match_paren(s: str, i: int, pwsh: bool) -> int:
    """s[i] 是 '('，返回配对 ')' 的下标（跳过引号）。"""
    depth, n, docs = 0, len(s), []
    esc = "`" if pwsh else "\\"
    while i < n:
        c = s[i]
        if not pwsh and c == "<" and s.startswith("<<", i):  # 里面的 heredoc：正文不参与配对
            m = None if s.startswith("<<<", i) else HEREDOC_RE.match(s, i)
            if m:
                docs.append((next(g for g in (m[2], m[3], m[5]) if g is not None), bool(m[1])))
            i = m.end() if m else i + (3 if s.startswith("<<<", i) else 2)
            continue
        if c == "\n" and docs:
            i += 1
            for delim, tabs in docs:
                while i < n:
                    j = s.find("\n", i)
                    j = n if j < 0 else j
                    line, i = s[i:j], j + 1
                    if (line.lstrip("\t") if tabs else line) == delim:
                        break
            docs = []
            continue
        if c == "#" and i and s[i - 1] in " \t\n;(":            # 注释里的引号和括号不算
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == esc:
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise LexError("单引号没有闭合")
            i = j + 1
            continue
        if c == '"':
            i += 1
            while i < n and s[i] != '"':
                if s[i] == esc:
                    i += 1
                elif s[i] == "$" and s[i + 1:i + 2] == "(":
                    i = _match_paren(s, i + 1, pwsh)
                i += 1
            if i >= n:
                raise LexError("双引号没有闭合")
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise LexError("括号没有闭合")


class _Lexer:
    def __init__(self, s: str, pwsh: bool):
        self.s, self.n, self.i, self.pwsh = s.replace("\r\n", "\n"), 0, 0, pwsh
        self.n = len(self.s)
        self.out: list = []
        self.w: Word | None = None
        self.comma = False             # PowerShell：刚读过数组逗号
        self.pending: list = []        # 等待读取正文的 heredoc：(分隔符, 是否去前导 tab, 是否展开, 占位)
        self.heredocs: list = []

    def word(self) -> Word:
        if self.w is None:
            self.w = Word(listed=self.comma)
            self.comma = False
        return self.w

    def flush(self):
        if self.w is not None:
            self.out.append(self.w)
            self.w = None

    def at_cmd_start(self) -> bool:
        if not self.out:
            return True
        t = self.out[-1]
        if isinstance(t, Op):
            return t.text not in REDIRECT_OPS
        return isinstance(t, Word) and not t.quoted and t.text in CMD_START_WORDS | {"for"}

    def dollar(self):
        """处理 $...；self.i 指向 $。"""
        s, w = self.s, self.word()
        nxt = s[self.i + 1:self.i + 2]
        if nxt == "(":
            j = _match_paren(s, self.i + 1, self.pwsh)
            inner = s[self.i + 2:j]
            arithmetic = not self.pwsh and inner.startswith("(") and inner.endswith(")")
            w.subs += _arith_or_cmd(inner) if arithmetic else [inner]
            w.text += s[self.i:j + 1]
            w.var = True
            self.i = j + 1
            return
        if nxt == "{":
            j = _brace_end(s, self.i)
            w.subs += _subs_in(s[self.i + 2:j])            # ${x:-$(cmd)} 里的命令会执行
            w.text += s[self.i:j + 1]
            w.var = True
            self.i = j + 1
            return
        w.text += "$"
        if nxt and (nxt.isalnum() or nxt in "_?!@*#$-"):
            w.var = True
        self.i += 1

    def double_quote(self):
        s, w = self.s, self.word()
        w.quoted = True
        self.i += 1
        while True:
            if self.i >= self.n:
                raise LexError("双引号没有闭合")
            c = s[self.i]
            if c == '"':
                if self.pwsh and s[self.i + 1:self.i + 2] == '"':
                    w.text += '"'
                    self.i += 2
                    continue
                self.i += 1
                return
            if not self.pwsh and c == "\\":
                nx = s[self.i + 1:self.i + 2]
                if nx == "\n":
                    pass
                elif nx and nx in '"\\$`':
                    w.text += nx
                else:
                    w.text += "\\" + nx
                self.i += 2
                continue
            if c == "`":
                if self.pwsh:
                    w.text += s[self.i + 1:self.i + 2]
                    self.i += 2
                else:
                    self.backtick()
                continue
            if c == "$":
                self.dollar()
                continue
            w.text += c
            self.i += 1

    def backtick(self):
        j = self.i + 1
        while j < self.n and self.s[j] != "`":
            j += 2 if self.s[j] == "\\" else 1
        if j >= self.n:
            raise LexError("反引号没有闭合")
        w = self.word()
        w.subs.append(self.s[self.i + 1:j].replace("\\`", "`"))
        w.text += self.s[self.i:j + 1]
        w.var = True
        self.i = j + 1

    def read_heredocs(self):
        """self.i 在换行之后，依次读取等待中的 heredoc 正文。"""
        for delim, strip_tabs, expand, holder in self.pending:
            body = []
            while True:
                if self.i >= self.n:
                    break              # bash 允许到文件尾结束
                j = self.s.find("\n", self.i)
                j = self.n if j < 0 else j
                line = self.s[self.i:j]
                self.i = min(j + 1, self.n)
                if (line.lstrip("\t") if strip_tabs else line) == delim:
                    break
                body.append(line)
            holder["body"] = "\n".join(body)
            holder["expand"] = expand
        self.pending = []

    def run(self) -> list:
        s = self.s
        while self.i < self.n:
            c = s[self.i]
            if self.pwsh and c == "@" and s[self.i + 1:self.i + 2] in {"'", '"'} and self.w is None:
                q = s[self.i + 1]
                m = re.compile(r"\n" + q + "@").search(s, self.i)
                if not m:
                    raise LexError("here-string 没有闭合")
                self.word().quoted = True
                self.w.text = s[self.i + 2:m.start()].lstrip("\n")
                if q == '"':                           # 双引号 here-string 里的 $(...) 会执行
                    self.w.subs += _subs_in(self.w.text, True)
                self.i = m.end()
                continue
            if c == "'":
                w = self.word()
                w.quoted = True
                j = s.find("'", self.i + 1)
                while self.pwsh and j >= 0 and s[j + 1:j + 2] == "'":
                    j = s.find("'", j + 2)
                if j < 0:
                    raise LexError("单引号没有闭合")
                w.text += s[self.i + 1:j].replace("''", "'") if self.pwsh else s[self.i + 1:j]
                self.i = j + 1
                continue
            if c == '"':
                self.double_quote()
                continue
            if c == "\\" and not self.pwsh:
                nx = s[self.i + 1:self.i + 2]
                if nx == "\n":
                    self.i += 2
                    continue
                # 反斜杠后面是普通字符：多半是 Windows 路径，保留分隔含义（偏保守）
                self.word().text += "/" if re.match(r"[\w.]", nx or "") else nx
                self.i += 1 if re.match(r"[\w.]", nx or "") else 2
                continue
            if c == "`":
                if self.pwsh:
                    nx = s[self.i + 1:self.i + 2]
                    if nx != "\n":
                        self.word().text += nx
                    self.i += 2
                else:
                    self.backtick()
                continue
            if c == "$":
                self.dollar()
                continue
            if c == "#" and self.w is None:
                j = s.find("\n", self.i)
                self.i = self.n if j < 0 else j
                continue
            if self.pwsh and c == ",":
                self.flush()
                self.comma = True
                self.i += 1
                continue
            if c in " \t\r" or (self.comma and c == "\n"):
                self.flush()
                self.i += 1
                continue
            if self.pwsh and c in "{}":
                self.flush()
                self.out.append(Op(c))
                self.i += 1
                continue
            if not self.pwsh and self.w is None and self.at_cmd_start():
                if s.startswith("((", self.i):
                    j = _match_paren(s, self.i, False)
                    if s[j - 1] == ")":
                        self.out.append(Word("((...))", quoted=True, subs=_arith_or_cmd(s[self.i + 1:j])))
                        self.i = j + 1
                        continue
                m = re.match(r"\[\[\s", s[self.i:self.i + 3])
                if m:
                    e = re.compile(r"\s\]\](?=$|[\s;&|)])").search(s, self.i)
                    if not e:
                        raise LexError("[[ 没有闭合")
                    self.out.append(Word("[[...]]", quoted=True, subs=_subs_in(s[self.i + 2:e.start()])))
                    self.i = e.end()
                    continue
            op = next((o for o in OPS if s.startswith(o, self.i)), None)
            if self.pwsh and op in {"<<", "<<-", "<<<", "<&", "<>"}:
                op = "<"
            if op is None:
                w = self.word()
                w.text += c
                if c in "*?[{":
                    w.glob = True
                self.i += 1
                continue
            if op in REDIRECT_OPS and self.w is not None and not self.w.quoted and \
                    re.fullmatch(r"\d+|\*" if self.pwsh else r"\d+", self.w.text):
                self.w = None           # 2> 里的 fd 编号属于重定向，不是参数
            self.flush()
            if op in {"<", ">"} and s[self.i + 1:self.i + 2] == "(":   # 进程替换
                j = _match_paren(s, self.i + 1, self.pwsh)
                self.out.append(Word(s[self.i:j + 1], quoted=True, subs=[s[self.i + 2:j]]))
                self.i = j + 1
                continue
            self.i += len(op)
            if op in {"<<", "<<-"}:
                m = re.compile(r"[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([^\s;&|<>()]+))").match(s, self.i)
                if not m:
                    raise LexError("heredoc 缺少结束标记")
                raw = next(g for g in (m.group(1), m.group(2), m.group(4)) if g is not None)
                holder = {}
                self.pending.append((raw, op == "<<-", m.group(4) is not None and not m.group(3), holder))
                self.out.append(("heredoc", holder))
                self.i = m.end()
                continue
            self.out.append(Op(op))
            if op == "\n" and self.pending:
                self.read_heredocs()
        self.flush()
        return self.out


def _subs_in(text: str, pwsh: bool = False, procsub: bool = True) -> list:
    """一段不按普通命令解析的文本（算术、[[ ]]、here-string）里的 $(...) 和反引号命令。
    procsub=False：算术里没有进程替换。"""
    out, i = [], 0
    while i < len(text):
        if text.startswith("$(", i):
            j = _match_paren(text, i + 1, pwsh)
            inner = text[i + 2:j]
            out += _arith_or_cmd(inner) if inner.startswith("(") and inner.endswith(")") and not pwsh else [inner]
            i = j + 1
        elif procsub and text.startswith(("<(", ">("), i) and not pwsh:  # [[ -r <(cmd) ]] 的进程替换会执行
            j = _match_paren(text, i + 1, pwsh)
            out.append(text[i + 2:j])
            i = j + 1
        elif text[i] == "`" and not pwsh:
            j = text.find("`", i + 1)
            if j < 0:
                raise LexError("反引号没有闭合")
            out.append(text[i + 1:j])
            i = j + 1
        else:
            i += 1
    return out


def _starts_group(words: list) -> bool:
    """{ 前面只有开头保留字（then { / do { / ! { / time {）、time -p 或 function 名 时，{ 是命令组开头。"""
    if all(not w.quoted and w.text in CMD_START_WORDS for w in words):
        return True
    return len(words) == 2 and not words[0].quoted and (
        (words[0].text == "time" and words[1].text == "-p") or words[0].text == "function")


def parse(cmd: str, pwsh: bool = False) -> list:
    """返回按顺序排列的 Command、"(" / ")"（子 shell 边界，供调用方保存/恢复目录）和 "{" / "}"（命令组边界）。"""
    out: list = []
    cur = Command()
    toks = _Lexer(cmd, pwsh).run()

    def end(piped: bool = False, cond: bool = False):
        nonlocal cur
        cur.to_pipe = piped
        if cur.words or cur.redirects or cur.heredocs:
            out.append(cur)
        cur = Command(after_pipe=piped, after_cond=cond)

    k = 0
    while k < len(toks):
        t = toks[k]
        if isinstance(t, tuple):
            cur.heredocs.append(t[1])
        elif isinstance(t, Op):
            if t.text in REDIRECT_OPS:
                nxt = toks[k + 1] if k + 1 < len(toks) else None
                if isinstance(nxt, Word):
                    cur.redirects.append((t.text, nxt))
                    k += 1
                else:
                    cur.redirects.append((t.text, None))
            else:
                end(piped=t.text in {"|", "|&"}, cond=t.text in {"&&", "||"})
                if t.text in {"(", ")"} or (pwsh and t.text in {"{", "}"}):
                    out.append(t.text)               # PowerShell 的 { } 是脚本块/语句块：里面的 cd 不一定执行
        elif not t.quoted and ((t.text == "{" and _starts_group(cur.words)) or (t.text == "}" and not cur.words)):
            end(piped=cur.after_pipe)
            out.append(t.text)                       # 命令组边界（只在命令开头才算，grep { x 里的 { 是参数）
        else:
            cur.words.append(t)
        k += 1
    end()
    return out
