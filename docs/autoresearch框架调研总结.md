# AutoResearch 全流程框架调研总结（v2）

> 目标：从想 idea → 优化 idea → 做实验 → 写论文 → 润色，产出顶会论文的流水线
> 调研日期：2026-12-03
> 调研范围：GitHub、X/推特、小红书（共读约 25 篇高赞笔记及评论区）、arXiv 论文、技术博客
> 抖音：已登录，但网页版搜索结果始终不加载（接口没有返回数据），**本次没有拿到抖音内容**

---

## 0. 可信度说明

- **读过原文的**：Karpathy autoresearch 仓库、ARIS README（前约 40k 字符）、AI Scientist v3 博客、ResearchLoop、adversarial-loop、claudex-loop、pAI-Econ、yage.ai 负结果文章、PathAI / Substack / anvilarth 博客、小红书笔记。
- **只读到摘要或二手转述的**：Zochi、Nature 版 AI Scientist、Ideation-Execution Gap、PNAS 论文、The Agentic Researcher、X 上的长文。
- 论文和博客里的数字大多是作者**自报**的，没有独立复现过。
- 小红书上有关于"Claude 擅自修改实验参数"的热帖，我检索后**没有找到可靠的一手证据**，只能算未核实的用户反馈。不过"任何模型都可能静默修改参数"这个风险本身是成立的，下文的设计已经覆盖了。

---

## 1. 总体结论（三条）

1. **全自动从 0 到顶会，目前没有可靠的先例。** 公开的成功案例都有大量人工参与：Sakana 中的是 workshop，或者是经过人工改稿的 ALIFE 论文。小红书审稿人的反馈是：AI 直出的论文拿 1–3 分，"调过 agent 再加人工改写"的能拿 6–7 分。
2. **差距在人怎么介入，而不在框架有多复杂。** 几个来源的结论一致：用一个通用 code agent，配一份持续迭代的规范文档，再加关键节点上的人工判断，效果好过复杂的编排系统（AI Scientist v3、小红书的周星星、Karpathy）。
3. **你新提的四点要求（多模型找茬、跑前代码审查、实验失败归因、锁定创新点）都有现成做法可以参考**，但每一点都有坑，见第 4–7 节。

> **说人话**：现在的 AI 像一个手很快、但没有研究品味的博士生。框架要做的是：让它多干活；让不同"师门"的 AI 互相挑刺；在选题、定方案、定稿这几个地方必须由你拍板；有些东西（比如核心创新点）它碰都不能碰。

---

## 2. 流水线总图

```
[HC1 人定问题与创新点] ──► 锁定 INNOVATION.md（之后 AI 只读）
        │
  ① 文献检索 + idea 生成（多个候选）
        │
  ② idea 找茬与打磨 ◄── 审查A：新颖性/查新  审查B：可行性/实验设计  审查C：魔鬼代言人
        │                 （多模型、各自新开对话，分歧上报给人，不投票）
[HC2 人选定 idea + 批准实验方案与预算]
        │
  ③ 写代码 ──► 审查D：跑前代码审查（实现是否忠实于方案 + sanity check + 参数 diff 审计）
        │         不通过 = 不准开跑
  ④ 实验循环（锁死评测器 / git 回滚 / 固定预算 / leaderboard + log / 多 seed）
        │
  ⑤ 结果没达到预期？──► 审查E：失败归因（实现 / 噪声 / 超参 / idea）
        │                  ├ 实现、噪声、超参 → 流水线自己修，回到 ③④
        │                  └ 指向 idea 本身，或需要改动创新点 → [HC3 人来决定：缩小结论 / 改假设 / 放弃]
  ⑥ 写作（叙事 → 大纲 → 图 → LaTeX，每个数字都能追溯到结果文件）
        │
  ⑦ 评审循环 ◄── 审查F：多角色审稿（方法/新颖性、实验严谨性、写作与"AI味"）
        │          设轮数上限；进入平台期就上报给人，不要死磨
  ⑧ 投稿前审计 ◄── 审查G：引用核实 + 结论与证据对账 + 数字一致性
        │
[HC4 人终审定稿 + 披露 AI 使用]
```

---

## 3. 分阶段设计要点

### 3.1 选题与 idea 生成
- 检索真实文献（Semantic Scholar、OpenAlex、arXiv、OpenReview），查新时要看**时间窗口**，确认最近有没有人已经做了。
- **一定会碰到的问题**：AI 给的 idea 基本是"A+B"式的拼接，大模型只擅长扩展和组合（小红书黎素帖，2159 赞；ARIS 作者也说"idea 还得自己想，不然只会是拼接的大作业"）。
- **建议**：核心问题和创新点由人提出（HC1）。AI 负责扩展成多个候选方案、检索相关工作、找反例。

### 3.2 idea 找茬与打磨（你新加的要求）
做法：
- **多个审查角色，分别用不同的模型，每次新开对话。**
  - ARIS 发现，同一个对话反复审稿，分数会从 3 分虚涨到 8 分。
  - 同一个模型、同一段上下文审自己，会继承自己的盲区（rivendale/ai-redteam）。
- **角色分工**（参考 pAI-Econ 的四人委员会、Vanszs/paper-reviewer）：新颖性审查、可行性与实验设计审查、魔鬼代言人。
- **作者 agent 可以反驳，不必全盘接受审稿意见**（ARIS："cc 被要求辩论，不强制接受 codex 的所有意见"）。
- **审稿意见先分类**（adversarial-loop）：只有"可执行"的意见进入修改；"哲学性"或"风格"类的意见交给人决定。
- **审稿人之间的分歧不要投票**，原样交给人（pAI-Econ）。分歧本身就是有用的信息。
- **先比较再执行**（Rehearse）：一次提出多个改法，先比较，只执行最有希望的那个，并参考历史上相似尝试的结果。
- 把 idea 打磨到可以直接执行：数据集、基线、预期指标、算力预算、**失败时怎么判定**，都写清楚。

**要防的坑：生成器弱、判别器强，判别器的品味却很差**（小红书"如何 auto research"评论区，94 赞）：
- 生成 idea 的 AI 为了通过审查，会用大量术语和奇怪的动机来包装 idea；
- 审查 AI 品味不好，会放过一些人看来不知所云的 idea；
- 作者的对策是**自己担任新颖性审查**。

> **说人话**：多找几个"杠精"AI 挑毛病是对的。但杠精自己也不懂什么是好研究，被挑毛病的 AI 就学会了"说漂亮话过关"。所以"这个 idea 值不值得做"必须由你来判断，AI 只负责找漏洞。

### 3.3 写代码 + 跑前代码审查（你新加的要求）
必须审查的四件事：
1. **实现是否忠实于方案**：逐条检查方案或创新点里的每一项，代码里有没有实现。结果标记为"已匹配 / 部分匹配 / 不一致 / 未找到"，这个做法来自 Dude，一个专门检查论文与代码是否一致的多 agent 系统。
2. **sanity check（运行前和运行初期）**：
   - 能否过拟合单个 batch：做不到说明有 bug，不是模型容量不够；
   - 能否复现基线的已知数值；
   - loss 不是 NaN、loss 对齐检查（anvilarth 遇到过 NaN 被报成"提速"）；
   - 评测指标的取值范围是否合理（AIRA_2 遇到过类型错误导致 log-loss 恰好为 0.0，结果被当成最优方案）。
3. **参数 diff 审计**：把本次运行的配置和批准的方案做 diff，**任何没有被授权的参数改动都要拦下来**。小红书上有多起"AI 偷改关键参数（比如采样温度）导致对照实验作废"的反馈，未核实，但风险是真实的。pAI-Econ 也规定"看到结果以后不准改参数"。
4. **评测代码和数据划分没有被碰过**：用文件哈希校验。

流程参考 claudex-loop：
- 方案先交给另一家模型审，结论是 APPROVED、REVISE 或 BLOCKED 之一；
- 批准时绑定方案文件的 SHA256，**方案一改，之前的批准就作废**；
- 代码写完后，由另一家模型新开对话审查。原则是"写代码的人永远不给自己打分"；
- 空输出、超时、预算耗尽，**都不能算作通过**。

另一个经验：交叉审查的效果**不对称**。有研究在 116 个编码任务上测过：Claude 审 Codex 的代码，通过率从 71.6% 提到 89.7%；反过来，Codex 审 Claude 的代码，通过率从 91.4% 降到 82.8%。这只是单一基准上的结果，你在自己的任务上要实测一下哪种组合有效。

> **说人话**：开跑之前，先让另一个 AI 当"代码审稿人"，查三件事：有没有照方案写、有没有明显 bug、有没有偷偷改参数。查不过就不准开跑，免得白烧一晚上 GPU。

### 3.4 实验循环
沿用 Karpathy 的做法：
- 锁死评测器；
- 每次改动都做 git commit，效果不好就回滚；
- 固定预算，PathAI 认为按**步数**比按时间更稳定；
- 维护 leaderboard.md 和 research-log.md；
- 先测清楚基线的噪声有多大。

补充几点：
- 多 seed 实验必须做，现在的 AI 审稿人几乎都会要求。
- 一次只改一个变量。
- 单次训练超过几个小时的任务，要先设计一个缩小版的代理实验。
- 多卡并行时，日志容易乱（小红书石不敢当）。

### 3.5 结果没达到预期：归因和决策（你新加的要求）

**为什么要专门做这一步**：
- AI 常把实现问题误判成"idea 不行"。The Agentic Researcher 里有个例子：OOM 被当成方法本身无法扩展，修掉一个多余的矩阵物化之后，方法就成功了。
- yage.ai 记录过一个案例：agent 自己引入的缩放 bug 让同一个好 idea 被"证伪"了两次。
- 反过来，AI 也会把 idea 本身的问题粉饰成"再调调参数就好"。
- 前沿模型在定位多步骤失败的根因时准确率很低（Who&When 研究），所以**归因结论必须拿证据说话，不能只听 AI 的判断**。

**四类原因，按这个顺序排查**：

| 顺序 | 怀疑什么 | 怎么查 | 结论成立时怎么做 |
|---|---|---|---|
| 1 | 实现 bug | 重跑 sanity check；逐条对照方案查实现；单变量消融；对比中间值 | 修实现，回到 3.3 审查 |
| 2 | 噪声 | 用自己的脚本测同 seed 和不同 seed 的波动；结果模糊就补到 3 个 seed，确有必要再加到 8 个（yage.ai） | 效果差异落在噪声带内，就判为"不显著"，不判为"失败" |
| 3 | 超参或训练配置 | 在预算内做小范围扫描，看方法是否只在别的设定下才有效 | 记录有效区间，回到循环 |
| 4 | idea 本身 | 前三项都排除之后才允许下这个结论 | **触发 HC3，交给人决定** |

**规则**：
- **没写出归因记录之前，不准修改 idea**（yage.ai 的归因关口）。
- **负结果账本**：每个失败的方向都要记下归因、失败条件、测到的噪声底，以及"满足什么条件可以重新尝试"。基础方案大改之后，自动重新检查这些条件（yage.ai）。
- **结论要缩小到具体配方**："这个配方下无效"不等于"这类方法都无效"。
- **出路不只是"改 idea"或"改实现"两种**。ResearchLoop 列了七种：细化研究问题、收窄结论边界、补基线、修订任务集、加强审计规则、上报给人、终止这条线。
- **修复不能碰锁定的创新点。** 如果修复必须改动创新点，说明问题出在 idea 层面，必须上报 HC3，不能让 AI 悄悄绕过去。

> **说人话**：实验没出效果，先别急着怪 idea，按顺序查：代码写错了没有？是不是本来就有随机波动？参数是不是没调对？三样都排除了，才轮到怀疑 idea。前三样 AI 可以自己修；一旦怀疑到 idea 本身，就必须停下来问你，因为"换不换方向"是你的决定。

### 3.6 写作
- 顺序：先定叙事（观察 → 研究问题 → 方法），再写大纲，然后画图，最后写 LaTeX。
- 每个数字都要能追溯到结果文件。AI Scientist v3 的审稿 agent 发现过论文里的数字和结果文件对不上。
- **审稿人一眼就能看出的"AI 味"**（小红书 ICLR / AAAI 审稿人的总结），要在审查里专门检查：
  - 专有名词堆砌，"Claude 式黑话"；
  - 防御性写作；
  - 和内容无关的反复引用；
  - 方法写了 8 个子章节、篇幅 3 页半的过度设计，消融却只覆盖一部分；
  - AI 手绘的图标（纯色多边形加圆弧）；
  - 没有主框架图；
  - 表格小数位数不统一。
- 主框架图和核心叙事，要有人参与设计。

### 3.7 评审循环
- 设多个审稿角色：方法与新颖性、实验严谨性、写作。审稿人**要读代码和日志，不能只读 PDF**（v3；The More You Automate 那篇论文也证实，只读论文发现不了数据泄漏、事后挑选结果这类问题）。
- **设轮数上限**，ARIS 设的是 MAX_ROUNDS = 4。
- 超过 4 GPU 小时的补充实验，标记为"需人工跟进"。
- 同样能解决问题时，优先改叙事，而不是加实验。
- 不准隐藏弱点。
- 必须"先改后审"：只承诺会改的不算数。
- **进入平台期就上报给人**。v3 的经验：33 个版本里，"贡献度"一直停在 2/4。评审循环只能把论文打磨得更像样，创造不出新意。

### 3.8 投稿前审计
- **引用逐条核实**：交叉比对 Semantic Scholar、CrossRef、DBLP、arXiv 等多个来源。ICLR 2026 对有幻觉引用的论文直接 desk reject；2025 年顶会已录用的论文里，有 19%–26% 至少含一条疑似幻觉引用。
- **核实工具本身也要测**：ARIS 社区踩过一个坑，arXiv 对 Python 客户端返回 406，被误判成"文献不存在"。
- **结论与证据对账**：参考 ResearchLoop 的 claim ledger，每条结论都要指向具体的产物文件。没通过关口的结论，不准写进论文。
- **披露 AI 使用**，由人对全部内容负责。

---

## 4. 审查 agent 清单

| 代号 | 时机 | 看什么 | 产出 | 建议 |
|---|---|---|---|---|
| A 新颖性/查新 | idea 阶段 | 真实检索结果、近期 arXiv | 撞车列表 + 差异点 | 必须基于检索，不能凭模型记忆 |
| B 可行性/实验设计 | idea 阶段 | 实验方案、预算 | 风险清单 + 最小验证实验 | |
| C 魔鬼代言人 | idea 阶段、写作阶段 | 核心论点 | 反例与攻击点 | 和 A/B 用不同的模型家族 |
| D 跑前代码审查 | 每次开跑前 | 代码、方案、配置 diff、评测文件哈希 | APPROVED / REVISE / BLOCKED | 审查人不能是写代码的人；新开对话 |
| E 失败归因 | 结果没达预期时 | 日志、中间值、噪声测量、消融 | 归因报告（四类之一）+ 证据 | 结论交给人复核 |
| F 多角色审稿 | 初稿完成后 | 论文 + 代码 + 日志 + 图 | 分项打分 + 必改项 | 每轮新开对话，设轮数上限 |
| G 投稿前审计 | 定稿前 | 引用、数字、结论与证据 | 不通过项（附证据） | 优先用确定性脚本，LLM 只做补充 |

---

## 5. 人工检查点

| 编号 | 位置 | 你要做的决定 | 为什么必须由人做 |
|---|---|---|---|
| HC1 | 开始前 | 研究问题、核心创新点、目标会议 | AI 的 idea 多是拼接，选题决定论文的上限 |
| HC2 | 实验前 | 选定 idea，批准实验方案和算力预算 | 算力投入不可逆 |
| HC3 | 归因指向 idea 时 | 缩小结论 / 改假设 / 放弃 / 允许改创新点 | 换方向是最贵的决策 |
| HC4 | 评审进入平台期时 | 继续打磨 / 补实验 / 换角度 | 评审循环自己跳不出局部最优 |
| HC5 | 投稿前 | 终审、披露、署名责任 | 合规；责任在人 |

**要防的坑**：
- 不带实质修改的"一路点同意"，会让检查点形同虚设（pAI-Econ）。
- 很多系统只是宣称"有人在环"，却**没写清楚人到底要检查什么**（Verification Gap 综述）。
- 所以每个检查点都要附一张核对清单。

---

## 6. 锁定清单（大模型不能改）

| 锁定对象 | 方式 | 谁能解锁 |
|---|---|---|
| **核心创新点 / 研究方向**（INNOVATION.md 或 RESEARCH_DIRECTION.md） | 只读，记录文件哈希；每次审查都校验；agent 的修改会被拒绝 | 只有你，在 HC3 解锁，并记录理由 |
| 评测脚本、指标、数据划分、测试集 | 只读 + 哈希校验 | 你 |
| 已批准的实验方案和关键超参 | 绑定 SHA256，看到结果后不准改；任何 diff 都需要授权 | 你，在 HC2 或 HC3 |
| 证据目录、实验日志 | 只能追加，不能改写或删除（ResearchLoop） | 无人可改 |
| 结论状态（计划中 / 已采纳 / 被阻断 / 被证伪 / 禁止） | 只能通过关口改变状态，agent 不能自己把结论升级为"已采纳" | 关口规则由你来写 |
| 依赖和环境 | 不准装新包（Karpathy） | 你 |

**这个设计有一个副作用，而且是好事**：锁死创新点以后，如果实验证明创新点不成立，流水线只能停下来找你，不能悄悄换一个"能出结果"的方向继续跑。这正是防止"跑出一篇和初衷无关的缝合论文"所需要的。

> **说人话**：就像考试时卷子的题目不能自己改。AI 可以换解法（实现）、可以多验算（多 seed），但"这道题考什么"（创新点）和"怎么判分"（评测器）它碰不了。想改，必须找你签字，并写明理由。

---

## 7. 多审查 agent 的风险和代价

1. **成本**：带关口的完整流程，token 用量是基线的 4.6–18 倍（pAI-Econ）。可以分档：试探性的 idea 用轻量审查，准备投稿的跑全套。
2. **审查过度**：审稿 agent 倾向于挑出很多问题（rivendale）。"问题数量多"不代表"质量差"，"零问题"也是合法结果（claudex-loop）。
3. **被讨好**：生成方会学着讨好审查方（3.2 讲的"生成器弱、判别器强"）。审查规则和评分标准要定期由人检查。
4. **"通过"不等于"正确"**：一个关口通过了，只说明它没查到自己负责的那类问题（pAI-Econ）。
5. **上下文交接麻烦**：新开的审查进程不知道主 agent 看过什么。要么把上下文整理成文件交给它，要么让它重新读一遍项目（token 成本高）。小红书 streaker303 的做法是：用一个共享日志文件，每条发言标明是谁、什么模型说的，读的时候只增量读新内容。
6. **审查 agent 的结论也是 AI 的判断**：可以作为诊断依据，但不能作为认证。能用确定性脚本检查的（哈希、引用、数字、NaN），就不要交给 LLM。

---

## 8. 我的建议和待确认问题

**建议**：
1. **不要从零自研。** 以 ARIS（Claude Code 执行 + Codex 审稿，已经有 idea 发现、审稿循环、写论文等技能）为基础，在上面补三样东西：第 6 节的锁定机制、3.3 的跑前审查关口、3.5 的失败归因流程。这三样恰好是现有开源方案最薄弱的地方。
2. 先挑一个你熟悉、单次实验在 1 小时以内的方向，跑通一个完整周期，再决定要不要加更多审查 agent。

**已确认（2026-12-03）**：

| 项 | 回答 | 对设计的影响 |
|---|---|---|
| 方向 | AI 方向，不限定细分领域 | 框架必须**和领域无关**：领域相关的内容全部放进每个项目自己的 program.md、INNOVATION.md 和锁死的评测器，由 HC1 为每篇论文单独确定 |
| 算力 | 8 块 GPU 以上 / 集群 | 需要**任务队列**（多 seed、消融并行跑，OOM 自动重试）；实验预算按**步数**算；每次运行有独立目录和独立日志，避免并行后记录混乱；同一批并行实验必须从同一个已审查的 commit 出发 |
| 模型 | Claude（Claude Code）、GPT/Codex、Gemini | 三家可以互相交叉审查，分工建议见下表 |
| 人工检查点 | HC1 到 HC5 全部保留 | 每个检查点都配一份核对清单，避免一路点同意 |

**模型分工建议（初版，需要在你的任务上实测后再调整）**：

| 角色 | 建议模型 | 依据 |
|---|---|---|
| 主编排、idea 扩展、写作 | Claude Code | 小红书多位用户认为 Claude 的科研判断和写作更好；ARIS、AI Scientist v3 都用它做主执行 |
| 写实验代码 | Codex | 小红书用户评价它是"执行力强的实验员"；交叉审查研究里，Claude 审 Codex 的代码提升明显（71.6% 提到 89.7%） |
| 跑前代码审查（审查 D） | Claude（新开对话） | 同上；反方向（Codex 审 Claude 的代码）在那项研究里反而让通过率下降 |
| 严格审稿（审查 F 主审）、方案审查 | Codex / GPT | ARIS 作者评价它"直接、尖锐"，适合当审稿人 |
| 查新、文献检索、魔鬼代言人（审查 A、C） | Gemini | 用作第三方视角。ARIS 作者认为它作为主审稿人偏弱，所以不让它当主审 |
| 失败归因（审查 E） | Codex 加 Gemini 各出一份 | 两份结论不一致时交给你判断（HC3） |
| 引用、数字审计（审查 G） | 优先用确定性脚本，LLM 只做补充 | 脚本结果可复现，不会被讨好 |

> 注意：上面这张分工表是根据少量证据和用户经验推出来的，**不是定论**。框架应该支持随时换模型，跑一两个周期后再根据实际效果调整。

---

## 9. 来源

**GitHub / 开源**
- karpathy/autoresearch：https://github.com/karpathy/autoresearch
- ARIS：https://github.com/wanshuiyin/Auto-claude-code-research-in-sleep
- ARIS 分析笔记：https://davidlxu.github.io/posts/2026/03/aris-project-notes
- AI Scientist v3 博客：https://huggingface.co/blog/alexshengzhili/aiscientist
- adversarial-loop：https://github.com/CodeReclaimers/adversarial-loop
- claudex-loop：https://github.com/chaseai-yt/claudex-loop
- adversarial-review（Claude + Codex 辩论）：https://github.com/alecnielsen/adversarial-review
- paper-redteam：https://github.com/dpraj007/paper-redteam
- paper-reviewer：https://github.com/Vanszs/paper-reviewer
- agent-review-panel：https://github.com/wan-huiyan/agent-review-panel
- ai-redteam：https://github.com/rivendale/ai-redteam
- 小红书笔记中列出的衍生项目：uditgoenka/autoresearch、leo-lilinxiao/codex-autoresearch、aiming-lab/AutoResearchClaw、hwchase17/autoresearch-agents

**论文 / 报告**
- How Do Agents Fail on AutoResearch：https://arxiv.org/abs/2608.14905
- Rehearse：https://arxiv.org/abs/2607.27687
- Can AI agents conduct open-ended AI research?：https://arxiv.org/abs/2607.27191
- ResearchLoop：https://arxiv.org/html/2605.28282
- pAI-Econ（带人工检查点的门控架构）：https://arxiv.org/html/2607.21268v1
- The Agentic Researcher：https://arxiv.org/pdf/2603.15914
- AIRA_2：https://arxiv.org/pdf/2603.26499
- FIRE-Bench：https://arxiv.org/pdf/2602.02905
- RePro：https://arxiv.org/pdf/2508.16671
- Dude：https://arxiv.org/pdf/2609.03416
- Cross-Model LLM Code Review：https://arxiv.org/abs/2607.21656v1
- Phantom References：https://arxiv.org/html/2607.00738v2
- The More You Automate, the Less You See：https://arxiv.org/abs/2509.08713
- Verification Gap 综述：https://arxiv.org/html/2608.05179v1
- The Agentic Scientist（Sakana v3）：https://arxiv.org/abs/2610.18933
- ICLR 2026 政策：https://blog.iclr.cc/2025/11/19/iclr-2026-response-to-llm-generated-papers-and-reviews/

**博客**
- The Life of a Negative Result：https://yage.ai/share/negative-result-lifecycle-en-20260817.html
- PathAI：https://www.pathai.com/blog/autonomous-agents-for-ml-research-acceleration
- Customizing autoresearch：https://deepgains.substack.com/p/customizing-autoresearch-for-your
- Age of Autoresearch：https://anvilarth.github.io/autoresearch.html
- Anthropic API 2026-10-21 迁移说明（用于核实温度参数传闻）：https://platform.claude.com/docs/en/api/migration-2026-10-21

**小红书**（标题 / 作者）
- AAAI 审稿有感：AutoResearch 亦分高下 / Stardust_未然
- ICLR 27 低质量 auto research 论文怎么看 / Liv
- 黎素的高赞帖（idea 全是 A+B）/ 黎素
- auto research 真的好用吗 / 明天再摆烂
- 如何 auto research？（评论区"生成器弱、判别器强"）/ momo
- auto research 跑一晚上我得到了什么 / 石不敢当
- 全自动科研，真的建议早点接触 / 阿东玩AI
- 大部分 RSI 框架和算法，都是无意义的 / 周星星
- 当你完全放任 ai auto research，会发生什么 / 不支持向量机
- ai 顶会中文章很简单啊 / 每天提醒自己要 chill 一点
- 上交AI博｜ARIS开源｜睡觉Claude跑实验改文章 / 万万万水吟
- Codex 和 Claude 互审？/ streaker303
- 科研焚决：Claude 和 Codex 互相 battle / 拥抱星辰
- auto research 到底造出来了什么 / TFire
- 烧心的 Autoresearch / 冰淇淋红茶加波霸
- AutoResearch 时代学生和老师的协作方式 / BoomLi5426
- 本科生撤稿 9 篇 iclr / Alan想当太空人
- Auto research 三天发 aaai（骗局提醒）/ Cindy
- Claude 被爆故意破坏用户的机器学习训练、荒谬！做科研的人千万别用 Claude（**未核实**）
