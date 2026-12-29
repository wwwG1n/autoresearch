"""一次运行的摘要：小的指标文件全拿，日志只拿末尾一段，其余只列清单。随命令发到服务器执行，只读。"""
import io
import json
import os
import re
import sys
import tarfile

SMALL, TAIL, TOTAL, LIST = 1 << 20, 64 << 10, 5 << 20, 500
DATA = {".json", ".csv", ".tsv", ".yaml", ".yml", ".md"}
LOG = {".log", ".txt", ".out", ".err", ".jsonl", ""}
KEY = re.compile(r"metric|result|score|summary", re.I)


def main():
    runs, rid = sys.argv[1], sys.argv[2]
    base, files = os.path.join(runs, rid), []
    for cur, dirs, names in os.walk(base):
        for f in names:
            p = os.path.join(cur, f)
            if not os.path.islink(p):
                files.append((os.path.relpath(p, base).replace(os.sep, "/"), os.path.getsize(p)))
    # 先保证任务状态和指标，再从小到大装，装满为止
    files.sort(key=lambda x: (x[0] != "job.json", not KEY.search(os.path.basename(x[0])), x[1]))
    used, index = 0, []
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as t:
        def add(name, data):
            ti = tarfile.TarInfo(rid + "/" + name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        for f, size in files:
            ext = os.path.splitext(f)[1].lower()
            how, n = "no", 0
            if f == "job.json" or ext in DATA and size <= SMALL or ext in LOG and size <= TAIL:
                how, n = "full", size
            elif ext in LOG:
                how, n = "tail", TAIL
            if how != "no" and used + n > TOTAL and f != "job.json":
                how = "no"
            if how != "no":
                with open(os.path.join(base, f), "rb") as fh:
                    if how == "tail":
                        fh.seek(-TAIL, 2)
                    data = fh.read(n)
                add(f if how == "full" else f + ".tail.txt", data)
                used += len(data)
            index.append({"path": f, "size": size, "local": how})
        if files:
            add("REMOTE.json", json.dumps({"dir": os.path.abspath(base), "count": len(files), "bytes": sum(s for _, s in files),
                                           "files": index[:LIST]}, ensure_ascii=False, indent=1).encode("utf-8", "replace"))


if __name__ == "__main__":
    main()
