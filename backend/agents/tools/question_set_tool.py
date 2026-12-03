from typing import Type

from langchain_core.tools import BaseTool

from backend.agents.agent.extract_agent import async_extract_tool
from backend.agents.agent.question_set_agent import async_question_set_tool
from backend.agents.skills import list_skills_loaded_by
from backend.middleware.logging import get_logger
from pydantic import BaseModel, Field

logger = get_logger(__name__)


class QuestionSetInput(BaseModel):
    query: str = Field(
        description="参考题目原文，加上用户这次的明确要求（如难度、题型）。学生画像由系统自动提供，不要写进来"
    )
    skill: str = Field(
        description="出题剧本名，按题目学科从 Skill 清单的出题剧本中选一个"
    )


class QuestionSetTool(BaseTool):
    name :str = "question_set_tool"
    description :str = (
        "根据已有的题目生成变式题。必须带 skill 参数：按题目学科从 Skill 清单的出题剧本中选一个名字。"
        "不要连续多次调用该工具，否则会导致最终结果无法返回"
    )
    args_schema : Type[BaseModel] = QuestionSetInput

    def _run(self, *args, **kwargs):
        raise NotImplementedError("QuestionSetTool 仅支持异步调用，请使用 _arun")

    async def _arun(self, query: str, skill: str = "", profile_text: str = "") -> str:
        """
        执行题目生成工具。

        profile_text 不在 args_schema 里（模型看不到、也填不了），由 tool_exec_node 从 state 注入。
        skill 在签名里给默认值：漏传和传错都走这里的白名单报错，报错里能列出可选项；
        通用的缺参提示不知道可选值，模型补参时没有依据。
        """
        allowed = [meta["name"] for meta in list_skills_loaded_by(self.name)]
        if skill not in allowed:
            # 前缀必须是【工具执行】：轮次用尽时只有这个前缀的 observation 会被跳过，
            # 别的前缀会被当成最终回答发给用户
            logger.warning("question_set_tool 收到无效的 skill：%r", skill)
            return f"【工具执行】skill 参数无效：'{skill}'。可选：{'、'.join(allowed)}"
        logger.info("question_set_tool 使用出题剧本：%s", skill)
        try:
            extract = await async_extract_tool(query)
            new_input = {
                'input': query,
                'extract': extract,
                'skill': skill,
                'profile_text': profile_text,
            }
            result = await async_question_set_tool(new_input)
            if 'error' in result:
                return f"【工具执行】生成变式题失败：{result['error']}"
            return f"【题目生成】已生成变式题：\n{result['result']}"
        except Exception as e:
            return f"【工具执行】生成变式题失败：{str(e)}"
