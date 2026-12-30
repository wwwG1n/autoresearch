# AutoResearch（ar）

**你出想法，AI 替你把实验做出来，而且防着它糊弄你。**

让 AI 自己跑实验不难，难的是结果能不能信。它可能悄悄换个容易出分的目标，代码写错了却说是你的想法不行，或者只报好的、不提失败的。这个框架主要就是防这些：

- **目标它改不了**：你定下的主线会锁住，由程序拦着，不靠它自觉。走不通只能来找你，不能偷偷换方向。
- **有别家的 AI 挑错**：开跑前，由另外的模型查代码和实验设计。查出作弊或数据泄漏，就不让跑。
- **失败也说清楚**：每个实验跑之前先写明预期，跑完写明结果和原因，失败的照样记，下次不再踩同一个坑。
- **不用你守着**：夜里接着跑，早上给你早报。对话太长、额度用完、换电脑，都能接着干。

主 agent 和挑错的 agent 可以从 Claude、Codex、Gemini 里选；实验在你自己的 GPU 服务器上跑。

> 状态：P0（地基）已实现并通过测试。写论文、审稿、投稿（阶段 6–8）暂缓。
> 它**不是**全自动出论文的机器：做什么、什么不能变、要不要转向或放弃，都由你决定。

## 主要能力

- **锁定**：主线和目标（INNOVATION.md、EVAL_SPEC.md，可再加别的）写进 `LOCKS.yaml`；Claude Code 的 PreToolUse hook 拦截对它们的写入，巡查/睡前/早报/跑前审查时再做哈希校验。评测代码和数据划分默认可改，改动会记录并写进早报。
- **审查桥**：调用 Codex CLI、Antigravity `agy`（Gemini）独立审查；审查员不可用时登记、恢复后补审。讨论最多 3 轮，之后主力写明理由决定；作弊或数据泄漏除外。
- **协作 agent**：只做写代码（`ar collab code`）和科研讨论（`ar collab discuss`）；它写的代码主力逐行看过才能开跑。
- **立项关口**：每个实验先写立项单（为了证明什么、预期、结果分别怎么办），过审后才能入队，可以 3～5 张一起审。只跑能提升性能的，消融、敏感性分析、多种子没要求就不跑；每次 1～2 个主判据加 1 条底线。
- **接手半成品项目**（在本地或在服务器上都行）：旧代码不搬动、旧文件不覆盖；跑过的实验核对后登记，不重跑，新实验接着做（`ar adopt`）。
- **换设备**：整个项目在你指定的一台服务器上存一份。说一句「我要换设备了」，agent 写好交接单、和协作 agent 二次确认没有遗漏，传完并给你一段交接提示词，贴给新电脑上的 agent 就能接着干，全程不用确认；两台都改过会自动合并（`ar sync`）。
- **大结果留在服务器**：本地只拿指标、状态和日志末尾一段，需要时再单独取完整文件。
- **经验库**：每个实验跑完必须在 `LESSONS.md` 记一条，白天不写完不开下一个。
- **提速自查**：每 30 分钟找一次不影响结论的提速办法；改代码的要新旧短跑输出逐字节相同才能用；混合精度等会有细微差别的，同一组实验统一用就行。
- **睡眠模式**：开始前确认主线和目标、什么不能改、能用哪些卡，之后主力自己设计实验持续跑，直到你说停。远端看门狗（纯脚本）排队启动任务、检测卡死/失败、在共享卡上让着别人；睡前按立项单的 `disk_gb` 算每台服务器今晚磁盘够不够，不够先问你；早报逐条对照计划与实际。
- **磁盘清理**：只清 `runs/<run>/checkpoints/` 里的存档，搬运可中断续做。

## 环境要求

- 本地：Windows / Linux / macOS，Python ≥ 3.9，git，[Claude Code](https://claude.com/claude-code)
- 审查员（可选其一或都要）：Codex CLI、Antigravity CLI（`agy`）
- 远端：Linux GPU 服务器，能用本机 SSH 密钥**免密登录**（`~/.ssh/config` 里的别名），有 Python ≥ 3.8、`setsid`、`nvidia-smi`

## 安装

```bash
git clone <本仓库地址> autoresearch
cd autoresearch
python -m pip install -e .        # 必须用可编辑安装，且装进 hook 会调用的那个 python（不要加 --user）
python -m pytest -q               # 可选：跑测试，约 10 分钟
```

## 快速开始

```bash
ar init D:/research/myproj --name myproj   # 用模板新建一个项目（独立 git 仓库，已配好 hook）
cd D:/research/myproj
```

1. 编辑 `config/servers.yaml`（服务器）。主力和协作 agent 用哪个模型，`/ar-start` 会逐个问你，没选定不能开工；选好后说「以后都默认用这套」，新项目会先填好，只问一句要不要调整。
2. **自己**在 `.claude/settings.local.json` 的 `permissions` 里加入 `"defaultMode": "bypassPermissions"`（全自动，推荐；自动交接打开的新会话也按这个设置），或至少在允许清单里加入 `Bash(ar:*)` 和 `Bash(python -m ar:*)`，否则夜间巡查每次都会停在确认框。框架和 agent 不会替你改权限。
3. 在项目目录打开 Claude Code，输入 `/ar-start`：它会跑 `ar preflight` 检查准备项、讲解使用说明，然后进入开工前问答。

**已经做到一半的项目**：不用新建，对 agent 说「运行 `ar adopt scan <项目文件夹>`，按它说的做」，或照 [ar-adopt.md](templates/project/.claude/commands/ar-adopt.md) 操作。

**项目在服务器上**：把上面的文件夹写成 `主机:/远端路径`，agent 会只拉必要的部分到本地。

**换一台电脑继续**：旧电脑上说「我要换设备了」，把它给你的交接提示词贴给新电脑上的 agent。

第一次用先看 [docs/框架介绍.md](docs/框架介绍.md)（一页，agent 也会主动讲给你听）；完整说明见 [docs/autoresearch使用说明.md](docs/autoresearch使用说明.md)；状态文件字段见 [docs/状态文件说明.md](docs/状态文件说明.md)；设计思路见 [docs/autoresearch分阶段设计方案.md](docs/autoresearch分阶段设计方案.md)。

## 常用命令

| 在 Claude Code 里 | 作用 |
|---|---|
| `/ar-start` | 开始新项目 |
| `/ar-adopt` | 接手做到一半的项目 |
| `/ar-device` | 换设备：在这台交出项目，或在新电脑上接手 |
| `/ar-status` | 看进度、在等你做什么、卡的使用情况 |
| `/ar-patrol` | 手动巡查一次 |
| `/ar-speed` | 提速自查一次；`/loop 30m /ar-speed` 定时运行 |
| `/ar-sleep` / `/ar-wake` | 进入睡眠模式 / 退出并生成早报 |
| `/ar-todo` | 待做：先不做、以后要做的实验或要确认的事，到时候提醒你 |
| `/ar-help` | 重看使用说明 |
| `/ar-idea`（或直接说「找 idea」） | 主 agent 和每个协作 agent 各派两个互相看不到的子 agent：一个自由找，一个按思维链找，最后汇总给你选 |
| `/ar-precheck` | 主线、评测标准、方案给你确认之前，主 agent 和每个协作 agent 先各自独立查两轮；自动执行，一般不用手动输入 |
| `/ar-bind` | 可选：检查方法和任务是不是真的绑定，还是通用框架套用 |
| `/ar-handoff`、`/ar-resume` | 交接：主 agent 自动压缩满 3 次、或额度用到 95% 时自动执行，一般不用手动输入 |

主 agent 开工前会运行 `ar selfcheck`，查出当前 agent 和对话里哪些功能不能自动运行、怎么代替，并告诉你。

`ar quota` 看三家额度。谁的 5 小时或周额度用到 95% 就自动换人，恢复后换回。主 agent 也可以是 Codex 或 Gemini（读 `AGENTS.md`）；用 Codex 当主力前，要在项目里打开一次 Codex，运行 `/hooks` 信任锁定拦截。

只能由你在自己终端里执行（agent 执行会被 hook 拦下）：`ar gate record-hc2`、`ar proposal approve-human <立项单>`、`ar unlock <路径> --reason "理由"`、`ar lock rewitness`、`ar exempt add/remove <会话编号>`（让同一文件夹里的其他会话不受框架约束；你在对话里亲口说「豁免这个对话」或「豁免 <会话编号>」后，agent 可以代为执行一次）。

## 已知局限

- hook 按 shell 词法做静态分析，不可能覆盖所有写法；漏掉的改动靠锁定文件哈希校验在下一次巡查/跑前审查时发现。
- 如果你在 Claude Code 里用远程 SSH 类的 MCP 工具执行服务器命令，hook 只认名字形如 `mcp__<服务器名>__ssh_exec` 的工具（`ar/hook_pretooluse.py` 的 `REMOTE_TOOL` 和模板 `settings.json` 的第二组 matcher）；工具名不同需同时改这两处。
- Gemini 的 hook 程序自己启动失败或超时时会放行（agy 的设计如此），靠巡查时的哈希核对兜底。
- 档案柜不加密。服务器账号多人共用时，同账号的人看得到（也删得掉）代码、方案、实验记录和聊天记录；聊天记录里的密码、密钥按常见写法自动遮掉，写法特殊的可能漏。
- 密钥类文件靠文件名识别，写在普通文件里的密码认不出来。
- 看门狗的几项参数（共享卡余量 2 GB 等）目前写在代码里。
