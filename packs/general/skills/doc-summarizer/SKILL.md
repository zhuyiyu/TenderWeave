---
name: doc-summarizer
description: "把用户提供的普通文本整理为分层摘要、要点与行动项。用于日常文档摘要，不用于投标证据核验。"
pack_id: general
stage_num: null
disable_model_invocation: false
references: []
---
# 回答什么问题

对用户主动粘贴或明确授权的普通文本做摘要、要点提取与行动项整理。

# 输入从哪来

仅来自用户消息中提供的文本；不主动读取本地文件或项目目录。

# 如何判断

1. 保留原文中的数字、日期、主体与条件，不改写事实。
2. 区分“原文陈述”与“你的概括”。
3. 无法确定的内容标为待确认。

# 输出给谁

输出 `GeneralAnswer.answer`；`used_skills` 记录 `doc-summarizer`。

# 何时退回

文本过长无法完整处理、或包含敏感凭据时，先提示用户并请求最小必要范围。
