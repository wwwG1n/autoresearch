"""看一个项目文件夹里有什么：本地直接调用，远端随命令发过去执行。只用标准库（Python 3.8+），只读。"""
import json
import os
import re
import subprocess
import sys
import tarfile

BIG_FILE, BIG_DIR, MANY_FILES = 20 << 20, 100 << 20, 1000
CODE_EXT = {".py", ".sh", ".ipynb", ".yaml", ".yml", ".toml", ".cfg", ".c", ".cc", ".cpp", ".cu", ".h", ".hpp", ".m", ".r", ".jl"}
RESULT_RE = re.compile(r"result|metric|score|eval|log|leaderboard|实验|结果|记录|日志", re.I)
RESULT_EXT = {".json", ".jsonl", ".csv", ".tsv", ".txt", ".log", ".md", ".xlsx", ".yaml", ".yml"}
SECRET_RE = re.compile(r"^(\.env(\..+)?|.+\.(pem|key|p12|pfx)|id_(rsa|ed25519|ecdsa|dsa).*|.*credentials?.*\.json|\.netrc)$", re.I)
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode", ".pytest_cache"}
SMALL = 1 << 20                                               # 拉到本地时，代码和文档以外的文件只要这么大以内的
DOC_EXT = {".md", ".rst", ".docx", ".pdf", ".tex", ".bib"}


def _ext(p):
    return os.path.splitext(p)[1].lower()


def scan(path, big_file=BIG_FILE, big_dir=BIG_DIR, many=MANY_FILES, listing=False):
    """大文件夹按"最上层、里面没有代码"来归并，避免列出几万条。"""
    path = os.path.realpath(path)
    tot, big, secrets, results, nested, links, files = {}, [], [], [], [], [], []
    rel = lambda p: os.path.relpath(p, path).replace(os.sep, "/")
    for cur, dirs, names in os.walk(path):
        k = rel(cur)
        if k != "." and os.path.exists(os.path.join(cur, ".git")):
            nested.append(k)
        for x in list(dirs):
            if os.path.islink(os.path.join(cur, x)):
                links.append(rel(os.path.join(cur, x)))
                dirs.remove(x)
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        n = size = code = 0
        for f in names:
            p = os.path.join(cur, f)
            r = rel(p)
            if os.path.islink(p):
                links.append(r)
                continue
            try:
                s = os.stat(p).st_size
            except OSError:
                continue
            n, size = n + 1, size + s
            code += _ext(f) in CODE_EXT
            files.append((r, s))
            if s >= big_file:
                big.append((r, s))
            if SECRET_RE.match(f):
                secrets.append(r)
            elif _ext(f) in RESULT_EXT and RESULT_RE.search(r):
                results.append(r)
        while True:                                           # 往上累加到每一层
            t = tot.setdefault(k, [0, 0, 0])
            t[0], t[1], t[2] = t[0] + n, t[1] + size, t[2] + code
            if k == ".":
                break
            k = os.path.dirname(k) or "."
    heavy, seen = [], set()
    for k in sorted(tot, key=lambda k: (k.count("/"), k)):
        n, size, code = tot[k]
        parts = k.split("/")
        inside = any("/".join(parts[:i]) in seen for i in range(1, len(parts)))
        if k != "." and not code and (size >= big_dir or n >= many) and not inside:
            heavy.append((k, n, size))
            seen.add(k)
    under = lambda r: any("/".join(r.split("/")[:i]) in seen for i in range(1, r.count("/") + 1))
    out = {"path": path, "code": {k: v[2] for k, v in sorted(tot.items()) if "/" not in k and k != "." and v[2]},
           "top_code": sorted(r for r, _ in files if "/" not in r and _ext(r) in CODE_EXT),
           "results": results, "big": [x for x in big if not under(x[0])], "heavy": heavy, "secrets": secrets,
           "nested": nested, "links": links, "git": os.path.isdir(os.path.join(path, ".git"))}
    if listing:
        out["files"] = [(r, s, under(r)) for r, s in files]
    return out


def choose(path, include=(), skip=()):
    """拉到本地的只要代码、配置、文档和小的结果文件；其余留在原处，记下位置和大小。"""
    r = scan(path, listing=True)
    hit = lambda f, xs: any(f == x or f.startswith(x.rstrip("/") + "/") for x in xs)
    take, left = [], []
    for f, s, heavy in r.pop("files"):
        if f in r["secrets"]:
            continue
        limit = BIG_FILE if _ext(f) in CODE_EXT | DOC_EXT else SMALL
        ok = not hit(f, skip) and (hit(f, include) or not heavy and s < limit)
        (take if ok else left).append((f, s))
    r["take"], r["take_bytes"] = [f for f, _ in take], sum(s for _, s in take)
    d = {}                                                    # 留下的按文件夹汇总，大文件单独列
    for f, s in left:
        k = f if s >= BIG_FILE else (os.path.dirname(f) or ".") + "/"
        for h, *_ in r["heavy"]:
            k = h + "/" if f.startswith(h + "/") else k
        x = d.setdefault(k, [0, 0])
        x[0], x[1] = x[0] + 1, x[1] + s
    r["left"] = sorted(([k, n, s] for k, (n, s) in d.items()), key=lambda x: -x[2])[:2000]
    if r["git"]:
        g = lambda *a: subprocess.run(["git", "-c", "safe.directory=*", "-C", r["path"], *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        r["git_ok"] = g("rev-parse", "HEAD").returncode == 0
        r["git_branch"] = g("symbolic-ref", "--short", "-q", "HEAD").stdout.decode("utf-8", "replace").strip()
        r["git_deleted"] = [x for x in g("ls-files", "-z", "-d").stdout.decode("utf-8", "replace").split("\0") if x]
        r["git_bytes"] = sum(os.path.getsize(os.path.join(c, f)) for c, _, fs in os.walk(os.path.join(r["path"], ".git", "objects"))
                             for f in fs)
    return r


def find_text(text, want):
    return bool(re.search(r"(?<![\d.])%s(?!\d)" % re.escape(str(want)), text))


def verify(path, items):
    """在原处核对旧实验的证据：文件在不在、数字在不在里面。"""
    path, out = os.path.realpath(path), []
    for f, want in items:
        p = os.path.realpath(os.path.join(path, f))
        if p != path and not p.startswith(path + os.sep):
            out.append("不在项目文件夹里")
        elif not os.path.exists(p) or os.path.isfile(p) and not os.path.getsize(p):
            out.append("不存在或是空的")
        elif want is None:
            out.append("")
        elif not os.path.isfile(p):
            out.append("不是文件")
        else:
            with open(p, encoding="utf-8", errors="replace") as fh:
                out.append("" if any(find_text(x, want) for x in fh) else "nomatch")
    return out


def main():
    req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    path, op = os.path.expanduser(req["path"]), req["op"]
    if not os.path.isdir(path):
        sys.stderr.write("没有这个文件夹：%s\n" % path)
        sys.exit(3)
    out = sys.stdout.buffer
    if op == "tar":
        r = choose(path, req["include"], req["skip"])
        with tarfile.open(fileobj=out, mode="w|") as t:
            for f in r["take"]:
                t.add(os.path.join(r["path"], f), arcname=f, recursive=False)
    elif op == "bundle":
        sys.exit(subprocess.run(["git", "-c", "safe.directory=*", "-C", path, "bundle", "create", "-", "--all", "HEAD"], stdout=out).returncode)
    else:
        r = verify(path, req["items"]) if op == "verify" else choose(path, req["include"], req["skip"])
        out.write(json.dumps(r).encode("ascii"))


if __name__ == "__main__":
    main()
