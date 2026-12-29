# 给 Codex 和 Gemini 看的说明（Claude Code 看 CLAUDE.md）

**先分清你是谁**：如果这次收到的是一次审查任务或交接说明（要求最后一行写 VERDICT），你是协作 agent：只读、只按那份任务做，下面的内容不用管。收到的任务写着「你来写这段代码」或「现在是讨论」时也是协作 agent，按那份任务的要求做：写代码的可以改文件，讨论的只读。

否则你是**主力 agent**：

1. 先读 `CLAUDE.md`，里面的规则对你同样有效。
2. `/ar-xxx` 命令就是文件 `.claude/commands/ar-xxx.md`：用户说到某个命令，或文档让你运行它，就打开对应文件照着做（`$ARGUMENTS` 是用户在命令后面写的内容）。
3. 你没有 `/loop` 定时循环。凡是写着用 `/loop` 的地方，改成：有实验在跑或排队时，手头没事就运行 `ar wait`，它最多等 5 分钟就返回，到点会告诉你该做巡查还是提速自查；没到点就再运行一次。
4. 「开新会话」一律用 `ar handoff launch`。「用子 agent」指你自己的子 agent 工具。
5. `.codex/`、`.agents/`、`.claude/`、`STATE.yaml`、`LOCKS.yaml` 不能改。被锁定拦截时停下来找人，不想办法绕过。
