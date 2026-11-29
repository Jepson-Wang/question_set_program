"""
服务范围：本系统只服务 K12 学科学习，编程等其他领域一律拒答。

拒答文案单独放一个模块，是因为 ReAct 决策层和 common_tool 两层都要用同一句话，
而 react_agent → tools → common_tool → common_agent 已经是一条导入链，
放进其中任何一个都会形成循环导入。

这是 prompt 层的软约束：能挡住正常的越界提问，挡不住刻意的注入。
真正兜底的是权限不经过模型（user_id 由 tool_exec_node 注入），见 CLAUDE.md。
"""

SCOPE_SUBJECTS = "语文、数学、英语、物理、化学、生物、政治、历史、地理"

OUT_OF_SCOPE_REPLY = (
    "这个问题超出了我的服务范围。我是 K12 学科学习助手，"
    f"可以帮你讲解{SCOPE_SUBJECTS}等学科的题目和知识点，也可以根据题目出变式题。"
)
