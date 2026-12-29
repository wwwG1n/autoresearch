# PLAN（人批准的方案；小的创新点和工程做法可以改，主线和目标见 INNOVATION.md、EVAL_SPEC.md）

## 方案线
## 基线
## 预期结果
## 失败判据（1～2 个主判据 + 1 条底线，不设多重门槛）
## seed 策略（默认单 seed，见横切规则 B）

## 超参（机器可读，跑前关口对照这里记录改了什么，不拦）
```yaml
allowed_hparams:
  # 写法：连续范围用 {min, max}，离散取值用 {choices: [...]}，固定值用 {fixed: x}；init 为初值
  # lr: {min: 1.0e-5, max: 1.0e-3, init: 3.0e-4}
  # batch_size: {choices: [16, 32, 64], init: 32}
  # dataset: {fixed: cifar10}
sanity_commands:
  # 跑前关口逐条运行，全部退出码 0 且输出里没有 nan 才算通过。例如：
  # - python src/sanity/overfit_one_batch.py
  # - python src/sanity/reproduce_baseline.py --tolerance 0.5
```
