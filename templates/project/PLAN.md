# PLAN（HC2 锁定）

## 方案线
## 基线
## 消融设计（每个声称有贡献的模块都要有对应消融）
## 预期结果
## 失败判据（什么结果算没 work）
## seed 策略（默认单 seed，见横切规则 B）

## 预算与超参（机器可读，跑前关口和队列按这里检查）
```yaml
budget:
  total_gpu_hours: null        # HC2 批准的总预算
  big_experiment_gpu_hours: 20 # 超过就要人批（横切规则 A）
  max_steps_per_run: null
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
