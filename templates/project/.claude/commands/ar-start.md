---
description: 开始新项目：检查准备项、讲解说明、进入开工前问答
---
依次做，前一步没完成不进入下一步：
1. 运行 `ar preflight`。有「不通过」就告诉我怎么补，停在这里；「提醒」逐条念给我。
   不管 preflight 结果如何，都专门告诉我一次：要全自动运行（夜里巡查、自动交接打开的新会话都不弹确认框），需要我**自己**在 `.claude/settings.local.json` 的 `permissions` 里加 `"defaultMode": "bypassPermissions"`；锁定靠 hook 而不是确认框，开启后建议按使用说明第 6 节实测一次 hook 仍然拦截。你不能替我改这个设置。
2. 运行 `ar roles`，念出主力和审查员配置，问我要不要换（改 config/roles.yaml）。
3. 问我阶段 1（查文献）、阶段 2（写方案）有没有已经做过的、材料在哪；我确认后用 `ar skip <阶段> --material <文件>`。阶段 0 只能简化。
4. 运行 `ar help`，讲解使用说明，问我有没有疑问。
5. 我明确说看懂了之后，运行 `ar stage 0`，开始问「哪些绝对不能变」。材料里已经有的不重复问。结果写进 INNOVATION.md 和 EVAL_SPEC.md，由我确认（HC1）后再 `ar lock add`。
