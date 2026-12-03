from typing import Type

from langchain_core.tools import BaseTool

from backend.agents.agent.extract_agent import async_extract_tool
from backend.agents.agent.question_set_agent import async_question_set_tool
from pydantic import BaseModel,Field


class QuestionSetInput(BaseModel):
    query: str = Field(
        description="参考题目原文，加上用户这次的明确要求（如难度、题型）。学生画像由系统自动提供，不要写进来"
    )

class QuestionSetTool(BaseTool):
    name :str = "question_set_tool"
    description :str = (
        "根据已有的题目生成变式题"
        "不要连续多次调用该工具，否则会导致最终结果无法返回"
    )
    args_schema : Type[BaseModel] = QuestionSetInput

    def _run(self, *args, **kwargs):
        raise NotImplementedError("QuestionSetTool 仅支持异步调用，请使用 _arun")

    async def _arun(self, query: str, profile_text: str = "") -> str:
        """
        执行题目生成工具。

        profile_text 不在 args_schema 里（模型看不到、也填不了），由 tool_exec_node 从 state 注入
        """
        try:
            extract = await async_extract_tool(query)
            new_input = {
                'input': query,
                'extract': extract,
                'profile_text': profile_text,
            }
            result = await async_question_set_tool(new_input)
            if 'error' in result:
                return f"【题目生成】生成变式题失败：{result['error']}"
            return f"【题目生成】已生成变式题：\n{result['result']}"
        except Exception as e:
            return f"【题目生成】生成变式题失败：{str(e)}"
