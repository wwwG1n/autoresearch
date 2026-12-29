---
description: 开始新项目：检查准备项、讲解说明、进入开工前问答
---
用户给的是做到一半的项目（已经跑过实验）时，改走 `ar-adopt.md`。
`ar preflight` 只要求马上要用的东西：起步配齐最小依赖，优先用现有环境，现在用不上的模型、库、数据集先不装不下。
依次做，前一步没完成不进入下一步：
1. 运行 `ar preflight`。有「不通过」就告诉我怎么补，停在这里；「提醒」逐条念给我。
   不管 preflight 结果如何，都专门告诉我一次：要全自动运行（夜里巡查、自动交接打开的新会话都不弹确认框），需要我**自己**在 `.claude/settings.local.json` 的 `permissions` 里加 `"defaultMode": "bypassPermissions"`；锁定靠 hook 而不是确认框，开启后建议按使用说明第 6 节实测一次 hook 仍然拦截。你不能替我改这个设置。
2. **选模型，每个新项目都要问，我没回答就停在这里**：
   1. 运行 `ar models` 和 `ar roles`，拿到可选型号和当前默认。
   2. 分别问我，每题标出当前默认值：
      - 主 agent 用哪个型号。主 agent 就是我正在用的这个 agent（claude / codex / gemini），型号由我自己切换，你只登记；
      - 每个协作 agent（审查员）用哪一家、哪个型号、多高的推理强度、负责哪类审查（hard 挑代码和实验设计的错，broad 查新和一致性）。hard 和 broad 都要有人负责；允许和主 agent 用同一个模型，提醒我一次盲点即可，不劝阻。
      - 琐事（查进度、算显存和耗时、排队、清日志）谁做：主 agent 自己（`main`），还是派主 agent 自己的轻量子 agent（`subagent`，省主 agent 的上下文，拿主意的还是主 agent）；
      - 代码谁写：两边都写（`both`）、只由主 agent 写（`main`）、协作 agent 写由主 agent 逐行审（`collab`）。
      顺便告诉我：谁的 5 小时或周额度用到 95%，会自动换人，恢复后换回。协作 agent 里有 Codex 或主 agent 是 Codex 时，请我**自己**在这个项目里打开一次 Codex，运行 `/hooks` 信任锁定拦截，否则换成它当主力时拦截不生效。
   3. 登记：`ar roles set --main claude --main-model <型号> --reviewer name=codex,model=<型号>,effort=<强度>,roles=hard --reviewer name=gemini,model=<型号>,roles=broad --chores <main|subagent> --coder <both|main|collab>`。模型都用默认时可以不写 `--reviewer`，后两项必须问过我再填。
   4. 念出最后的 `ar roles` 结果让我核对。没登记时 `ar stage 0` 会被拒绝。之后我随时可以要求换，同样用 `ar roles set`。
   5. 问我**档案柜放哪台服务器**：整个项目会在那里存一份，换电脑时取出来接着干。只放一台；我不用换设备也可以不设。说清楚：账号如果是多人共用的，同账号的人看得到代码和记录，聊天记录也看得到，但里面的密码、密钥会自动遮掉。
      定了就 `ar sync setup <名字> --ssh <主机> --root <目录>`（这台电脑以后都用它就加 `--default`），再在后台运行一次 `ar sync push`。
   6. **比对规则**：运行 `ar rules scan`，它会列出全局规则、项目原有规则、项目记忆这些文件。逐个读完，和框架规则（`CLAUDE.md`、`.claude/commands/`）逐条比，看意思上有没有打架，不只看字面；记忆里和这个项目无关的不管。
      有冲突就写进 `RULE_CONFLICTS.yaml`，一条条讲给我听：两边各怎么说、按哪边会怎样、你建议哪边。**由我判断，你不自己挑**，也不改我的全局规则和记忆。我的决定原话写进 `decision`，再 `ar rules confirm`；一条都没有就 `ar rules confirm --none`，并告诉我你比对了哪些。没登记不能开工。
      我选的那边如果被框架的程序拦着做不到，直接告诉我，不想办法绕过。
   7. **检测哪些功能用不了**：单独运行一次 `ar selfcheck`（不要和别的命令连在一起写）。它查当前这个 agent、这个对话、这台电脑上哪些功能不能自动运行。
      「要处理」的，你能自己处理的当场处理；要我动手的，一条条告诉我怎么做。「做不到」的，告诉我影响什么、你用什么代替。提示要重新打开对话的，请我打开后再运行一次。没运行过不能开工。
3. 问我阶段 1（查文献）、阶段 2（写方案）有没有已经做过的、材料在哪；我确认后用 `ar skip <阶段> --material <文件>`。阶段 0 只能简化。
   我自己带了 idea 来的，问我一次要不要做「任务绑定检查」（查方法是不是换个任务也能照搬）；要做就照 `ar-bind.md`，不做就继续。
4. 运行 `ar help`，讲解使用说明，问我有没有疑问。
5. 我明确说看懂了之后，运行 `ar stage 0`，开始问「主线和目标是什么、哪些绝对不能变」。**先说你自己对目前主线和目标的理解**，再让我纠正；材料里已经有的不重复问。结果写进 INNOVATION.md 和 EVAL_SPEC.md。**请我确认之前，先照 `ar-precheck.md` 和每个协作 agent 各自独立查两轮**，没有问题和缺漏了再拿给我；我确认后 `ar lock add INNOVATION.md EVAL_SPEC.md`。默认只锁这两个；我要求多锁别的再加。
6. 写 PLAN.md 时，每一项先自问"现在不做它，主线能不能开干"：不能的写进「现在做」，能的写进「以后再做」。报给我时用大白话，每件事说清做什么、为什么现在做。
   请我批准方案（`ar gate record-hc2`）之前，照 `ar-precheck.md` 把 INNOVATION.md、EVAL_SPEC.md、PLAN.md 三份放在一起，各自独立查两轮。
