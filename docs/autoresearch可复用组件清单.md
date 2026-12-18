# AutoResearch 可复用组件清单（GitHub）

> 用途：按流水线阶段列出可以直接拿来组装的 skill、MCP 和开源项目
> 对应文档：[autoresearch框架调研总结.md](autoresearch框架调研总结.md)（下文的审查 A–G、HC1–HC5、锁定清单都指那份文档里的定义）
> 核实日期：2026-12-03。star 数、最近推送时间、许可证均通过 GitHub API 实时查询；**仓库代码本身没有逐个读过**，功能描述来自 README 或第三方介绍

**评级说明**
- ⭐ **推荐采用**：维护活跃、和我们的需求直接对应，可以作为底座或直接装
- ◐ **参考借鉴**：思路或设计值得抄，但项目太小、太旧或太专，不建议直接依赖
- ○ **备选**：需要时再看

---

## 0. 总览：哪些能复用，哪些得自己写

| 流水线部件 | 现成的 | 需要自己写 |
|---|---|---|
| 主干编排 | ARIS（最接近）、AI-Research-SKILLs | 把锁定、关口、账本接进去 |
| 文献检索、查新 | 多个论文检索 MCP、Zotero MCP | 查新时的时间窗口规则 |
| idea 生成与打磨 | ARIS idea 流程、CoI-Agent 思路 | 多审查角色的分工和分歧上报 |
| 跨模型审查 | PAL MCP、Codex CLI、Gemini CLI、claudex-loop | 各审查 agent 的提示词和核对清单 |
| 跑前代码审查（审查 D） | claudex-loop 的关口机制可借鉴 | **专门面向实验代码的审查清单**：方案逐条比对、sanity check、参数 diff、评测文件哈希 |
| 实验循环 | karpathy/autoresearch、uditgoenka/autoresearch、codex-autoresearch | 按步数算的预算、多 seed 队列 |
| 集群调度 | Slurm MCP（几个小项目）、W&B MCP | 任务队列的可靠性要自己兜底 |
| 失败归因（审查 E） | **没有现成的** | 四类归因流程 + 负结果账本 |
| 锁定机制 | **没有现成的** | 创新点、评测器、方案的哈希锁和解锁记录 |
| 写作 | 本机已装的写作类 skill、AI-Research-SKILLs 里的 ml-paper-writing | 结合"AI 味"清单定制 |
| 画图 | PaperBanana、academic-figures.skill | — |
| 审稿（审查 F） | DeepReviewer、paper-reviewer 等 | 要读代码和日志的审稿角色 |
| 投稿前审计（审查 G） | refchecker、citegate | 结论与证据对账（claim ledger） |

> **说人话**：大部分"体力活"零件都有现成的，可以直接拿来拼。真正缺的是"管住 AI 的那几道闸"：锁定创新点、开跑前查代码、失败后查原因。这三样恰好是这套框架和别人拉开差距的地方，需要我们自己写。

---

## 1. 主干与整套流水线（选一个当底座，其余参考）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 用法建议 |
|---|---|---|---|---|
| ⭐ | [wanshuiyin/Auto-claude-code-research-in-sleep](https://github.com/wanshuiyin/Auto-claude-code-research-in-sleep)（ARIS） | 20.4k / 2026-12-02 / MIT | Claude Code skill 包：idea 发现 → 实验 → 自动审稿循环 → 写论文 → 审计；Codex 当审稿人 | **推荐当底座**。已经有跨模型审稿、轮数上限、状态持久化、人工检查点（AUTO_PROCEED） |
| ⭐ | [Orchestra-Research/AI-Research-SKILLs](https://github.com/Orchestra-Research/AI-Research-SKILLs) | 15.0k / 2026-10-11 / MIT | 研究编排（autoresearch、ideation、写论文）加上训练、评测、MLOps 等工程类 skill，可以按类别装 | 按需挑选工程类 skill，比如 W&B、微调框架、评测 |
| ◐ | [aiming-lab/AutoResearchClaw](https://github.com/aiming-lab/AutoResearchClaw) | 15.0k / 2026-08-19 / MIT | 23 个阶段、高度自治的论文流水线，带自愈式执行器 | 参考它的阶段划分；自治程度太高，和我们"5 个人工检查点"的思路不一致 |
| ◐ | [SakanaAI/AI-Scientist-v2](https://github.com/SakanaAI/AI-Scientist-v2) | 7.6k / 2025-12-19 / 自定义许可 | 用 agentic 树搜索做实验的 AI 科学家 | 参考树搜索式的实验探索。许可证是自定义的，用之前要读条款 |
| ◐ | [SamuelSchmidgall/AgentLaboratory](https://github.com/SamuelSchmidgall/AgentLaboratory) | 6.0k / 2025-08-20 / MIT | 人给 idea，它出代码和报告 | 参考"人出 idea、AI 执行"的分工；已经一年多没更新 |

**本机已装的 skill（可以先拿来试）**：novelty-assessment、idea-generation、research-ideation、experiment-design、paper-write、ml-paper-writing、paper-audit、paper-claim-audit、citation-audit、paper-review、llm-council、ralph-loop、planning-with-files、zotero、latex-paper-en。

- 这些 skill 大多没写来源，**接进流水线之前要逐个读一遍内容**。
- 其中 llm-council（多个 CLI 独立出方案、匿名后再评判合并）可以直接用作"多审查 agent 投票前的独立意见收集"。
- paper-claim-audit（用零上下文的模型核对论文数字和结果文件）正好对应审查 G。

---

## 2. 文献检索与查新（审查 A、HC1）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 覆盖的数据源 | 备注 |
|---|---|---|---|---|
| ⭐ | [openags/paper-search-mcp](https://github.com/openags/paper-search-mcp) | 3.3k / 2026-10-02 / MIT | arXiv、PubMed、bioRxiv、Semantic Scholar 等，支持下载 PDF | 检索类 MCP 里最成熟 |
| ⭐ | [54yyyu/zotero-mcp](https://github.com/54yyyu/zotero-mcp) | 6.2k / 2026-12-02 / MIT | 你的 Zotero 文献库 | 让 agent 读你自己的文献库和笔记，比全网检索更贴近你的方向 |
| ○ | [surendranb/find-research-papers-mcp](https://github.com/surendranb/find-research-papers-mcp) | 8 / 2026-11-28 / MIT | arXiv、OpenAlex、Crossref、Semantic Scholar、PubMed | 一个工具查多个源；项目小 |
| ○ | [akapet00/semantic-scholar-mcp](https://github.com/akapet00/semantic-scholar-mcp) | 40 / 2026-05-07 / MIT | 只有 Semantic Scholar | 有引用图；功能简单 |
| ○ | [xingyulu23/Academix](https://github.com/xingyulu23/Academix) | 9 / 2026-02-02 / MIT | OpenAlex、DBLP、Semantic Scholar、arXiv、CrossRef | 带 DBLP，适合 CS；更新较少 |

> 注意：Semantic Scholar 不申请 key 也能用，但有限流，建议申请一个免费的 API key。另外 ARIS 社区踩过一个坑：arXiv 对 Python 客户端返回 406，被误判成"文献不存在"。任何检索 MCP 都要先拿已知存在的论文测一遍。

---

## 3. idea 生成、打磨与多模型找茬（审查 A、B、C，HC2）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 借鉴点 |
|---|---|---|---|---|
| ◐ | [DAMO-NLP-SG/CoI-Agent](https://github.com/DAMO-NLP-SG/CoI-Agent) | 512 / 2025-01-15 / Apache-2.0 | Chain of Ideas：沿着文献发展链生成 idea，有查新 agent | 按"文献演进链"组织 idea，比 A+B 拼接更有来龙去脉 |
| ◐ | [JinheonBaek/ResearchAgent](https://github.com/JinheonBaek/ResearchAgent) | 79 / 2025-08-24 / 无许可证 | 用多个 ReviewingAgent 迭代批评 idea | 审查角色的设计；没有许可证，只参考思路 |
| ◐ | [CodeReclaimers/adversarial-loop](https://github.com/CodeReclaimers/adversarial-loop) | 2 / 2026-05-23 / MIT | Claude 编排，Codex 和 Gemini 并行批评，意见分为可执行 / 已知 / 哲学 / 风格 / 含糊 | **意见分类 + 先定通过标准再验证**，直接抄进审查 B、C |
| ◐ | [ecfm/adversarial-review](https://github.com/ecfm/adversarial-review) | 2 / 2026-02-21 / MIT | 红队、蓝队对辩三轮后裁决 | 魔鬼代言人（审查 C）的辩论流程 |

> 没找到开源的"idea 锦标赛排序"（类似 Google AI co-scientist 那种 Elo 赛制），需要的话自己写，不难。

---

## 4. 跨模型调用与审查桥接（所有审查 agent 的基础设施）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 注意 |
|---|---|---|---|---|
| ⭐ | [openai/codex](https://github.com/openai/codex) | 137k / 2026-12-03 / Apache-2.0 | Codex CLI，可以用 `codex exec --sandbox read-only` 做只读审查 | ARIS 报告过 codex-cli 0.154 移除了 mcp-server 入口，导致审稿调用全部失败。**建议直接调 CLI，不要依赖它的 MCP 模式**，并锁定版本 |
| ⭐ | [google-gemini/gemini-cli](https://github.com/google-gemini/gemini-cli) | 110k / 2026-12-03 / Apache-2.0 | Gemini CLI，`gemini -p` 非交互调用 | 用作第三个审稿视角 |
| ◐ | [BeehiveInnovations/pal-mcp-server](https://github.com/BeehiveInnovations/pal-mcp-server)（原 Zen MCP） | 11.9k / 2026-11-23 / 自定义许可 | 在 Claude Code 里调用多家模型，做第二意见、共识、代码审查；`clink` 可以把其他 CLI 当子 agent | ⚠️ 有安全评测指出，它自带的预设会用 `--dangerously-bypass-approvals-and-sandbox` 启动 Codex、用 `--yolo` 启动 Gemini。**要么关掉 clink，要么改预设**，不能直接用 |
| ⭐ | [chaseai-yt/claudex-loop](https://github.com/chaseai-yt/claudex-loop) | 3.7k / 2026-12-01 / 自定义许可 | Claude 和 Codex 互审方案、互换角色实现；批准结果绑定方案的 SHA256；"写的人永远不给自己打分" | **审查 D 的关口机制直接抄这个**：APPROVED/REVISE/BLOCKED、哈希绑定、空输出不算通过 |
| ◐ | [alecnielsen/adversarial-review](https://github.com/alecnielsen/adversarial-review) | 52 / 2026-01-22 / 无许可证 | Claude 和 Codex 先各自审代码，再互相质疑对方的发现 | 只参考思路 |
| ◐ | [wan-huiyan/agent-review-panel](https://github.com/wan-huiyan/agent-review-panel) | 38 / 2026-09-22 / MIT | 4–6 个审稿 agent 辩论后由"最高裁判"定结论，有防止从众的机制 | 多审查 agent 的防从众设计 |

---

## 5. 实验循环与集群调度（实验阶段，审查 D、E 的数据来源）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 用法建议 |
|---|---|---|---|---|
| ⭐ | [karpathy/autoresearch](https://github.com/karpathy/autoresearch) | 101k / 2026-03-26 / 仓库无许可证文件（README 写的是 MIT） | 原版循环：program.md、锁死的评测器、git 回滚 | 照搬它的循环规范和 results.tsv 格式 |
| ⭐ | [uditgoenka/autoresearch](https://github.com/uditgoenka/autoresearch) | 6.9k / 2026-12-01 / MIT | Claude Code 插件，对任意可量化指标跑"改 → 验 → 留 / 丢"循环，也支持 Codex | 通用循环，可以直接装 |
| ◐ | [leo-lilinxiao/codex-autoresearch](https://github.com/leo-lilinxiao/codex-autoresearch) | 3.3k / 2026-11-18 / MIT | Codex 版通用 autoresearch | 如果实验代码交给 Codex 写，可以参考 |
| ⭐ | [wandb/wandb-mcp-server](https://github.com/wandb/wandb-mcp-server) | 72 / 2026-12-02 / MIT | W&B 官方 MCP，查询实验数据 | 失败归因时让 agent 读曲线和指标，不用自己翻日志 |
| ○ | [ksterx/srunx](https://github.com/ksterx/srunx) | 23 / 2026-12-02 / Apache-2.0 | Slurm 工具，可选 MCP，能查各分区 GPU 空闲情况 | 集群调度候选 |
| ○ | [mila-iqia/slurm_mcp](https://github.com/mila-iqia/slurm_mcp) | 4 / 2025-10-09 / MIT | Mila 的 Slurm MCP | 机构出品，但很少更新 |
| ○ | [romelllo/slurm-mcp](https://github.com/romelllo/slurm-mcp) | 0 / 2026-10-15 / MIT | 通过 SSH 写和提交 batch 任务、看队列 | 太新太小 |
| ○ | [iRahulPandey/mlflowMCPServer](https://github.com/iRahulPandey/mlflowMCPServer) | 11 / 2025-06-19 / 无许可证 | MLflow MCP | 用 MLflow 的话可以参考 |

> 你的集群用的是 Slurm 还是别的调度系统？这会影响选哪个。Slurm 类 MCP 都很小，**任务队列的可靠性（失败重试、OOM 降配、防重复提交）建议我们自己写一层**，MCP 只用来查状态。另外，这类 MCP 有集群的 SSH 权限，要限制它能执行的命令。

---

## 6. 写作与画图

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 备注 |
|---|---|---|---|---|
| ⭐ | [dwzhu-pku/PaperBanana](https://github.com/dwzhu-pku/PaperBanana) | 7.7k / 2026-11-12 / Apache-2.0 | 多 agent 生成论文插图 | 生成的是图片，不是可编辑源文件。审稿人能认出 AI 画的图，**框架图最好让人参与** |
| ◐ | [KageRyo/academic-figures.skill](https://github.com/KageRyo/academic-figures.skill) | 0 / 2026-11-29 / MIT | 规划、制作、审查论文图，保留可编辑源文件（TikZ、drawio、matplotlib） | 思路对，但项目很新 |
| ○ | [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp) | 23 / 2026-07-06 / MIT | 读、改、编译、同步 Overleaf 项目 | 你如果用 Overleaf 可以接；本地 latexmk 更简单可靠 |

搜索结果里提到的 Moonweave-Research/figure-agent（TikZ 画图插件），GitHub API 返回 Not Found，可能已经删除或改名，没有列入。

---

## 7. 审稿（审查 F）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 备注 |
|---|---|---|---|---|
| ◐ | [zhu-minjun/Researcher](https://github.com/zhu-minjun/Researcher)（DeepReviewer） | 410 / 2026-03-05 / 自定义许可 | 开源的 7B / 14B 审稿模型，有三种推理模式 | 可以本地部署，当一个"便宜的额外审稿人"；它的效果是作者自己评测的 |
| ◐ | [Vanszs/paper-reviewer](https://github.com/Vanszs/paper-reviewer) | 0 / 2026-11-23 / 无许可证 | 三个审稿角色（方法与新颖性、理论严谨性、实验与对抗）加 AC 元评审的 SKILL.md | 角色划分可以借鉴 |
| ◐ | [dpraj007/paper-redteam](https://github.com/dpraj007/paper-redteam) | 0 / 2026-06-24 / MIT | 四个"Reviewer 2"人格并行攻击论文的结论 | 投稿前的红队 |

> 关键提醒：现成的审稿工具**大多只读 PDF**。我们的审查 F 要求同时读代码、日志和结果文件，这一点得自己加。

---

## 8. 投稿前审计（审查 G）

| 评级 | 仓库 | ⭐ / 最近推送 / 许可证 | 是什么 | 用法 |
|---|---|---|---|---|
| ⭐ | [markrussinovich/refchecker](https://github.com/markrussinovich/refchecker) | 586 / 2026-12-02 / MIT | 用 Semantic Scholar、OpenAlex、CrossRef、DBLP、ACL Anthology 核对引用，支持 .bib、.bbl、PDF、LaTeX，能生成修正后的 BibTeX | **定稿前全文审计** |
| ⭐ | [chrisyangsong/citegate](https://github.com/chrisyangsong/citegate) | 101 / 2026-08-30 / MIT | 把引用核实做成 CI 关口或 pre-commit 钩子，还能监测撤稿 | **写作阶段每次提交都检查**，问题当场拦下 |
| ○ | [ASSERT-KTH/check-hallucinations](https://github.com/ASSERT-KTH/check-hallucinations) | 0 / 2026-10-20 / MIT | 上传 arXiv 前检查 BibTeX | 备选 |

结论与证据对账（claim ledger）没有现成项目。ResearchLoop 那篇论文给出了完整设计（结论状态、关口清单的 YAML 格式），我们按它的设计自己实现。本机已装的 paper-claim-audit 可以作为第一版。

---

## 9. 需要我们自己写的部分（现成项目都没有）

1. **锁定机制**：INNOVATION.md、评测器、数据划分、已批准方案的哈希登记和校验；只有人能解锁，解锁时记录理由。
2. **跑前实验代码审查（审查 D）的核对清单**：方案逐条比对、sanity check、参数 diff、评测文件哈希。关口机制借用 claudex-loop。
3. **失败归因（审查 E）+ 负结果账本**：四类原因的排查流程和账本格式（参考 yage.ai 和 ResearchLoop）。
4. **结论账本与证据关口**：参考 ResearchLoop 的设计。
5. **审查意见的分类、去重和分歧上报**：参考 adversarial-loop 和 pAI-Econ。
6. **5 个人工检查点的核对清单和交互方式**：在哪里通知你、你如何批准、批准结果如何记录。
7. **集群任务队列的可靠性层**。

---

## 10. 安全与选型注意

- **第三方 skill 本质上就是提示词**，可能夹带有害指令。装之前要通读，特别是会执行命令或联网的那些。
- **不要让任何组件默认带"跳过审批"或"yolo"模式**（PAL MCP 的预设就是反例）。审查 agent 一律只读运行。
- **有集群 SSH 权限的 MCP 要限制命令范围**，避免误删数据或占满队列。
- **锁定版本**：Codex CLI 出过版本升级后整条审稿链断掉的事（ARIS 的发布记录里有写）。
- **许可证**：自定义许可（AI-Scientist-v2、PAL MCP、claudex-loop、DeepReviewer）和无许可证的仓库，只参考思路，或者先读条款再用。

---

## 11. v2 新增组件（文献借鉴求解、实验立项）

核实日期：2026-12-03，数据来自 GitHub API。

### 11.1 文献借鉴求解（阶段 5b）

| 评级 | 组件 | ⭐ / 最近推送 / 许可证 | 是什么 | 用法 |
|---|---|---|---|---|
| ⭐ | [Asta Scientific Corpus Tool](https://allenai.org/asta/resources/mcp)（Ai2 官方 MCP） | 官方服务，不是仓库 | Semantic Scholar 语料的 MCP 接口，带**全文片段检索**（约 500 词的正文片段，仅限开放获取论文），还有引用遍历、作者检索 | 阶段 5b 的主力检索：能直接搜到"别人遇到 X 怎么做"的正文段落。需要 API key；第三方资料给出的接口地址不一致，**接入前以 Ai2 官方页面为准** |
| ⭐ | [Future-House/paper-qa](https://github.com/Future-House/paper-qa)（PaperQA2） | 9.7k / 2026-11-30 / Apache-2.0 | 针对科学论文的 agentic RAG：建全文索引，回答问题并附出处，还会检查撤稿 | 阶段 5b 第 3 步的精读提取。通过 LiteLLM 可以配置成用 Claude。没有官方 MCP |
| ◐ | [hummat/paperpipe](https://github.com/hummat/paperpipe) | 39 / 2026-11-25 / MIT | 面向 coding agent 的本地论文库：PDF、LaTeX 源码、公式、摘要，封装了 PaperQA2 并提供 MCP | 如果不想自己接 PaperQA2，可以用它当封装层。项目小，先试用 |
| ◐ | [AkariAsai/OpenScholar](https://github.com/AkariAsai/OpenScholar) | 1.7k / 2025-08-13 / Apache-2.0 | UW 和 Ai2 的科学文献综合模型，基于 4500 万篇开放论文，引用准确率达到人类专家水平 | 自己部署太重（需要大型数据存储），可以用公开 demo 做人工补充查询 |
| ✗ | asta-skill（Agents365-ai/365-skills） | 109 / 2026-11-02 / 无许可证 | 封装 Asta MCP 的 skill | **不装**：clawhub 标记它"检测到可疑模式"，而且没有许可证。直接接 Ai2 官方 MCP 即可 |

### 11.2 idea 与实验立项

| 评级 | 组件 | ⭐ / 最近推送 / 许可证 | 是什么 | 用法 |
|---|---|---|---|---|
| ⭐ | [K-Dense-AI/scientific-agent-skills](https://github.com/K-Dense-AI/scientific-agent-skills) | 59.4k / 2026-11-30 / MIT | 140 多个科学类 skill，含 hypothesis-generation、scientific-critical-thinking、literature-review、peer-review | **挑着用**：scientific-critical-thinking（评估证据强弱）可以给审查模型当评分标准；literature-review 可用于阶段 1。注意 hypothesis-generation 强制要求生成 AI 配图，要先删改 |
| ⭐ | ARIS 的 experiment-plan skill | 随 ARIS | 以论文结论为主线规划实验路线 | 作为立项单的起点（ARIS 是我们的底座） |
| ◐ | [dangeles/claude](https://github.com/dangeles/claude) 的 experimental-planner | 7 / 2026-08-10 / 无许可证 | 按"信息价值和资源成本"给候选实验排序，要求写可证伪的预测 | 只借思路：立项单的字段 4、6、8 |
| ◐ | experiment-design-planner（a-green-hand-jack/ml-research-skills） | 仓库已无法访问 | 要求先写证伪条件和决策规则，"说不出证伪条件的实验，就是还没准备好" | 只借思路：立项单的字段 4、5 |
| ◐ | Orchestra AI-Research-SKILLs 的 autoresearch skill | 随该仓库 | 两层循环：内环快速实验，外环每 5 到 10 个实验做一次综合复盘 | **只借两层循环的思路，不装这个 skill**：Snyk 审查给出"严重"级别警告，指出它要求未经用户同意就自主运行，并设置常驻循环 |
| ◐ | SAGE（论文 arXiv 2606.31478） | 论文 | 失败时同时保留多个候选原因，确认后按确定性规则映射到干预措施 | 阶段 5 和 5b 的设计参考 |

> 提醒：这一轮又发现两个被安全扫描标记的 skill（asta-skill、Orchestra 的 autoresearch）。再次说明第三方 skill 必须通读后再装。

---

## 12. 待你确认

1. **底座选 ARIS 吗？** 我的建议是选：最贴近我们的需求、维护最活跃（昨天还有提交）、MIT 许可证。缺点是功能多、体量大，要先读懂再改。
2. 集群用的是 **Slurm** 吗？有没有 W&B 或 MLflow？
3. 文献管理用 **Zotero** 吗？
4. 写论文用**本地 LaTeX** 还是 **Overleaf**？
