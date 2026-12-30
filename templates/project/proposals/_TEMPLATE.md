---
exp_ids: []           # 本立项单覆盖的实验编号，例如 [E012]；同一假设的一批最多 5 个
line: ""              # 所属方案线
gpu_hours: 0          # 预计 GPU 小时（整批）
steps: 0              # 每个实验的训练步数
vram_gb: 0            # 每个实验的显存需求（看门狗按它选卡、判断能否和别人共用）
disk_gb: 0            # 每次运行（每个 seed）大约写多少 GB：模型存档、日志、特征缓存都算（睡前对齐按它算今晚够不够）
based_on: ""          # 在哪个实验的基础上改的，例如 [E010]；第一个实验写 无
changes: ""           # 相对它改了什么，一两句（based_on 不是 无 时必填）；开跑后会自动补到那个实验的记录里
kind: ""              # mechanism 从机制上改进 | diagnose 查清一个失败原因 | baseline 基线 | tuning 调参 | ablation 消融 / sensitivity 敏感性分析 / multiseed 多种子 / control 公平对照（说明涨分不是别的原因带来的）/ rigor 只为更严谨（后五类用户没要求就不跑）
tuning_reason: ""     # 只有 tuning 要填：凭什么十分确认有很大帮助
user_request: ""      # 用户亲口要求的实验，把原话写在这
primary: []           # 1～2 个主判据，例如 ["8-shot 平均 AUROC 比基线高 1 个点"]
guard: ""             # 1 条底线保护，例如 "总体准确率不低于基线"
seeds: 1
seed_rule: null       # 多 seed 时填：B1 分数接近时补测基线波动（开头不跑，夜里不跑）| B3 怀疑是运气且影响下一步方向 | USER 用户要求
seed_reason: ""       # B1、B3 要填：哪个结果分不清是进步还是运气、结论会怎样影响方向
status: draft         # draft | revise | approved | running | done | failed | killed
result:               # 跑完由 agent 回填
  lesson_ids: []      # 对应 LESSONS.md 条目，例如 [L-007]
  outcome: null       # progress 有进展 | promising 有希望，带病因进入下一轮 | failed 没用
  weak_point: ""      # promising 要填：输在哪、下一轮怎么修
  hope_main: null     # 你对这条方案线的判断：高 / 中 / 低
  hope_collab: null   # 协作 agent 的判断（它用不了时写 未知）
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
<!-- 对照 primary 和 guard 写。写完问自己：真正有用的改进来考，会不会被这个标准误杀？会就改。
     小样本（<20）看胜率、中位数、两头各去掉同样多的截尾平均；不只去掉最高分，也不要求每个小分组都不能跌 -->

## 6. 候选比较
<!-- 至少 2 个备选实验，说明为什么选这个 -->

## 7. 更便宜的替代

## 8. 成本
<!-- GPU 小时、seed 数。主力自己估，只用来排队，没有预算上限 -->

## 9. 加速自查
<!-- 用了哪些加速办法，没用的为什么；用什么计算精度（同一组要比较的实验用同一种）；当前有几张可用卡，能否拆开并行 -->

## 10. 边际价值
<!-- 不跑的三种情况：答案已能推出 / 变化小于噪声带且不影响决定 / 和已有实验高度重复 -->

## 结果回填
<!-- 实际结果 vs 预测；并在上方 result 字段填 lesson_ids、outcome、hope_main、hope_collab。整体变强、只差一条附属细则的，写 promising，不要砍掉 -->
