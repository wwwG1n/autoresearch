# PLAN（人批准的方案；小的创新点和工程做法可以改，主线和目标见 INNOVATION.md、EVAL_SPEC.md）

## 现在做（不做它，主线就开不了干）
## 以后再做（对比对手、多种子、消融、公平对照、全量对账等，写明等到什么时候做）

## 方案线
## 基线（先只跑 1 遍，作为第一批正式实验）
## 预期结果
## 失败判据（1～2 个主判据 + 1 条底线，不设多重门槛）
## seed 策略（默认只跑 1 个；分数接近、分不清是进步还是运气时再补）

## 超参（机器可读，跑前关口对照这里记录改了什么，不拦）
```yaml
allowed_hparams:
  # 写法：连续范围用 {min, max}，离散取值用 {choices: [...]}，固定值用 {fixed: x}；init 为初值
  # 每个后面用注释写来历：公式（见 hparams/ 里的报告）、论文默认（哪篇）、还是手调。手调的照 ar-hparam.md 找依据
  # lr: {min: 1.0e-5, max: 1.0e-3, init: 3.0e-4}
  # batch_size: {choices: [16, 32, 64], init: 32}
  # dataset: {fixed: cifar10}
core_paths:
  # 实现核心方法的文件或文件夹，要列全。只有它们或主线变了，才再查一次有没有偏离创新点；不写就每次都查
  # - src/model/my_module.py
review_paths:
  # 会影响分数、或可能泄题的文件或文件夹，要列全：算分、数据划分、防泄漏、核心方法、训练流程。
  # 改了它们才找审查员；改别的（开关显卡、排队、同步、日志、说明文字）自测过了就放行。不写就每次改代码都审
  # 派活和防泄漏写在同一个文件里的，先拆开，不然改派活也会触发审查
  # - src/model
  # - src/train.py
sanity_commands:
  # 开跑前逐条运行，全部退出码 0 且输出里没有 nan 才算通过。只用一小批数据、几分钟内跑完，不在这里复现基线。例如：
  # - python src/sanity/smoke.py          # 训练到出分走一遍，测通流程
  # - python src/sanity/check_leak.py     # 训练和测试没有重叠
  # - python src/sanity/check_metric.py   # 用已知答案验证算分没错
```
