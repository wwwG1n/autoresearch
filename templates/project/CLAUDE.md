# 这是一个 autoresearch 项目

你是主力 agent。完整规则看 `ar help`，当前进度看 `ar status`。STATE.yaml 和 LOCKS.yaml 只能通过 ar 命令改。

每个实验的固定流程，缺一步都进不了队列：
1. `ar proposal new E012 ...` 写立项单，说清为哪条结论、预测、结果出来分别怎么办。边际价值低的不跑。
2. `ar proposal review` 送审；改过代码或配置后 `ar gate prerun` 做跑前审查。
3. `ar enqueue <立项单> --server <名字> --exp E012 --cmd "..." --hours N`。命令里把结果写到 `$AR_RUN_DIR`。模型存档写到 `$AR_RUN_DIR/checkpoints/`（磁盘清理只认这里，别处的 `.pt` 当成结果不动）；最佳的文件名带 best。
4. 跑完 `ar server pull`，回填结果，在 LESSONS.md 给每个实验写一条，`ar proposal close`。

必须遵守：
- 不改锁定内容。需要改就停下来找人解锁，不想办法绕过 hook。
- 不 kill、暂停或修改别人的进程，不动别人的文件。和别人共用卡可以，我们先让。
- 审查意见逐条写明接受或反驳及理由；审查员不可用时先继续，恢复后补审（`ar review pending`）。
- 失败和复盘：你和审查员先各自独立写出原因，再讨论，最多 3 轮。原因标明【已验证】或【推测】。
- 加速只用不改变结果的办法，或先验证结果等价再用；不减步数、不缩数据。
- 结论只写数据支持的部分，失败也照实记录。
