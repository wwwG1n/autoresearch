---
exp_ids: []           # 本立项单覆盖的实验编号，例如 [E012]；同一假设的一批最多 5 个
line: ""              # 所属方案线
gpu_hours: 0          # 预计 GPU 小时（整批）
steps: 0              # 每个实验的训练步数
vram_gb: 0            # 每个实验的显存需求（看门狗按它选卡、判断能否和别人共用）
disk_gb: 0            # 每次运行（每个 seed）大约写多少 GB：模型存档、日志、特征缓存都算（睡前对齐按它算今晚够不够）
seeds: 1
seed_rule: null       # 多 seed 时必须填 B1/B2/B3/B4
reserve: false        # 夜间储备实验为 true
status: draft         # draft | revise | approved | running | done | failed | killed
result:               # 跑完由 agent 回填
  lesson_ids: []      # 对应 LESSONS.md 条目，例如 [L-007]
  progress: null      # true / false：是否达到第 5 节的"实质进展"
  prediction_hit: null
  discard: false      # true = 这批运行的模型存档没用了，磁盘不够时可按白名单删（被 leaderboard/CLAIMS 引用的照样不删）
---

## 1. 服务于哪条结论
<!-- 必须指向 INNOVATION.md 或 CLAIMS.yaml 的具体条目（例如 C2）。指不出来不准跑 -->

## 2. 假设

## 3. 预测
<!-- 预期结果 + 把握程度（高 / 中 / 低） -->

## 4. 决策表
<!-- 结果是 A 就做什么，是 B 就做什么。不管结果如何下一步都一样 → 不准跑。可写"提前停止"条件 -->

## 5. 实质进展的判定
<!-- 满足任一：改变某条结论状态 / 排除或确认一个失败原因 / 预期提升超过噪声带并朝 PLAN 目标前进 -->

## 6. 候选比较
<!-- 至少 2 个备选实验，说明为什么选这个 -->

## 7. 更便宜的替代

## 8. 成本
<!-- GPU 小时、seed 数（多 seed 引用 B 条款） -->

## 9. 加速自查
<!-- 横切规则 E：用了哪些 A/B 档加速，没用的为什么；当前有几张可用卡，能否拆开并行 -->

## 10. 边际价值
<!-- 不跑的三种情况：答案已能推出 / 变化小于噪声带且不影响决定 / 和已有实验高度重复 -->

## 结果回填
<!-- 实际结果 vs 预测；并在上方 result 字段填 lesson_ids、progress、prediction_hit -->
