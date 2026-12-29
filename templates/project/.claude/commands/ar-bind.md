---
description: 任务绑定检查（可选）：方法是真的依赖这个任务，还是通用框架直接套用
argument-hint: "[方案文件，可选]"
---
找完 idea 选定后、或用户自己给出 idea 后，问一次要不要做；用户说不做就跳过，不再问。
1. 把目标任务和方案（核心思路、模块、实验设计）写成一个文件，运行 `ar idea bind --task "…" --plan <文件>`，得到 `ideas/BIND-…/prompt.md`。提示词是用户的原文，不改写。
2. 你先独立回答第 1、2 点，存成同目录的 `main.md`；写完之前不问协作 agent。
3. 逐个问协作 agent：`ar collab discuss --topic bind --fresh --mine <main.md> --file <prompt.md> --to <名字>`。
4. 对照各自的结论。都判「强绑定」就直接说够紧，不硬挑毛病。有人判「偏弱」或「明显套壳」，再和协作 agent 一起做第 3 点：`ar collab discuss --topic method`，提 1～2 个离了这个任务就不成立的结合点，说清最该先验证的风险。
5. 用大白话讲给用户：几家各判哪一档、分歧在哪、建议怎么改。**改不改由用户定**。
