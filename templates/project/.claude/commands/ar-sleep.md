---
description: 进入睡眠模式（先做睡前对齐）
argument-hint: "[预计起床时间，例如 08:00]"
---
预计起床时间：$ARGUMENTS（没写就问我）。
1. 运行 `ar status` 和 `ar patrol`，弄清现状。
2. 运行 `ar sleep brief`，把生成的文件逐节写好：今晚的主线、我的理解、今晚的队列（能不能撑到天亮）、早上你能拿到什么、夜里的预案、我不确定的地方。
3. 把内容讲给我听，逐条问我不确定的地方。我纠正了哪里，就改文件和队列，再复述改动的部分。
4. 我明确确认后：`ar sleep enter --wake HH:MM --confirmed`。只有我一直没回复时才用 `--unconfirmed`，这时夜里只能补 PLAN 里已计划的实验。
5. 进入后用 `/loop 20m /ar-patrol` 开始巡查。
