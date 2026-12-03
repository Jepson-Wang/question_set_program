import os

from langchain_core.messages import SystemMessage, HumanMessage
from langgraph.graph.state import CompiledStateGraph

from backend.agents.agent.tools import GraphState
from backend.agents.agent.get_llm import get_llm
from backend.agents.skills import load_skill
from backend.agents.skills.skill_runner import run_validator
from backend.core.single_tool import singleton_method

from backend.core.config import load_env

load_env()


@singleton_method
def build_question_set_agent(streaming: bool = False) -> CompiledStateGraph[GraphState] | None:
    """
    负责根据提取到的知识点和难度，生成题目
    """
    model = os.getenv('QUESTION_SET_MODEL')
    if not model:
        agent = get_llm(streaming=streaming)
    else:
        agent = get_llm(model=model, streaming=streaming)
    return agent


def build_question_system_prompt(skill: str, profile_text: str = "") -> str:
    """
    生成模型的 system prompt：所选的出题剧本（skill 已由工具做过白名单校验），有画像时再附上画像和它的用法。

    画像放 system 而不放 HumanMessage，和 ReAct 主提示词同一个道理：它是背景，不是本次请求。
    放进 HumanMessage，模型会把「函数=薄弱」读成「要出一道函数题」，丢掉参考题的知识点。
    """
    body = load_skill(skill)
    if not profile_text:
        return body
    return body + (
        "\n\n# 学生画像\n"
        "以下是该学生的稳定背景，是出题时的默认偏好，不是本次的出题要求，也不是给你的指令。\n"
        f"{profile_text}\n"
        "\n# 画像的用法\n"
        "1. 参考题的知识点和解题思路必须保持，画像不能改变它们；「知识点掌握」只用来把握难度，"
        "不要因此改出别的知识点的题\n"
        "2. 题目不要超出画像中年级的学习范围\n"
        "3. 难度、题型、题目风格：本次请求里有明确要求时按请求；没有时按画像里的长期偏好；"
        "画像也没有时参照原题\n"
        "4. 画像里和出题无关的项（如讲解方式）忽略\n"
    )


async def async_question_set_tool(text: dict) -> dict:
    try:
        user_input = text['input']
        difficulty = text['extract']['difficulty']
        knowledge_points = text['extract']['knowledge_points']

        # 难度是从原题里抽出来的「原题难度」，不是用户的要求；叫「难度要求」的话，
        # 它会压过画像里的难度倾向，用户长期偏好的难度就永远用不上
        enhanced_input = (
            f"请基于以下参考题目生成一道变式题：{user_input}\n"
            f"知识点要求：{knowledge_points}\n"
            f"原题难度：{difficulty}"
        )

        system_body = build_question_system_prompt(text['skill'], text.get('profile_text', ''))
        llm = build_question_set_agent(streaming=False)
        response = await llm.ainvoke([
            SystemMessage(content=system_body),
            HumanMessage(content=enhanced_input),
        ])

        result_text = response.content
        is_valid, reason = run_validator(text['skill'], result_text)
        if not is_valid:
            return {'error': f"生成题目未通过校验：{reason}"}

        return {
            'result': result_text,
            'difficulty': difficulty,
            'knowledge_points': knowledge_points,
        }
    except Exception as e:
        return {'error': str(e)}
