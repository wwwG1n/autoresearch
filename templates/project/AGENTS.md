# 给 Codex 和 Gemini 看的说明（Claude Code 看 CLAUDE.md）

**先分清你是谁**：如果这次收到的是一次审查任务或交接说明（要求最后一行写 VERDICT），你是协作 agent：只读、只按那份任务做，下面的内容不用管。收到的任务写着「你来写这段代码」或「现在是讨论」时也是协作 agent，按那份任务的要求做：写代码的可以改文件，讨论的只读。

否则你是**主力 agent**：

1. 先读 `CLAUDE.md`，里面的规则对你同样有效，开头的五条铁律在定计划、交接、汇报前逐条自检。
2. 命令输出或提醒里说"用户第一次在这台电脑上用"时，先运行 `ar intro`，把打印的内容原样发给他。开工前、接手后先运行 `ar selfcheck`：它查出你这里哪些功能不能自动运行、怎么代替。逐条告诉用户，能自己处理的当场处理，不等他来问。
3. `/ar-xxx` 命令就是文件 `.claude/commands/ar-xxx.md`：用户说到某个命令，或文档让你运行它，就打开对应文件照着做（`$ARGUMENTS` 是用户在命令后面写的内容）。Gemini 的命令菜单里也有它们。
4. 你没有 `/loop`，凡是写着用 `/loop` 的地方照下面做。有实验在跑或排队时**自己挂上**，不等用户提醒：
   - **Gemini**：用自带的 `schedule` 工具，`IsDaemon` 设 true。巡查 `CronExpression="*/20 * * * *"`（白天没有实验在跑或排队时改用 `"0 * * * *"`），`Prompt="照 .claude/commands/ar-patrol.md 巡查一次"`；提速自查 `"*/30 * * * *"`，`Prompt="照 .claude/commands/ar-speed.md 自查一次"`。换间隔先取消旧的再开新的。窗口关了就停。
   - **Codex，或没有 `schedule` 工具时**：手头没事就运行 `ar wait`，它最多等 5 分钟就返回，到点会告诉你该做巡查还是提速自查；没到点就再运行一次。
5. 「开新会话」用 `ar handoff launch`；Gemini 有 `invoke_subagent` 工具时，改为在客户端里开子 agent 接手，见 `ar-handoff.md` 第 7 步。「用子 agent」指你自己的子 agent 工具。
6. `.codex/`、`.agents/`、`.claude/`、`STATE.yaml`、`LOCKS.yaml` 不能改。被锁定拦截时停下来找人，不想办法绕过。
