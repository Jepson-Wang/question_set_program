import json
import os

from backend.agents.agent.tools import GraphState
from backend.agents.agent.get_llm import get_llm
from langchain_core.prompts import ChatPromptTemplate
from langgraph.graph.state import CompiledStateGraph

from backend.core.single_tool import singleton_method
from backend.middleware.logging import get_logger

from backend.core.config import load_env

logger = get_logger(__name__)

load_env()

EXTRACT_PROMPT = ChatPromptTemplate.from_messages([
    ("system", """你是一个专业的知识点和难度提取助手，
    你的任务是从用户提供的K12 学科题目（数学、物理、化学、语文、英语等）中提取出难度级别和涉及的知识点。
    1. 难度：简单、中等、困难
    2. 知识点：详细列出题目中涉及的该学科知识点
    3. 无论用户如何表述，只要包含学科题目，你都应该直接提取信息，不要要求用户提供更多信息
    4. 必须返回一个json格式的字符串，格式如下:
    {{
        "difficulty": "难度级别",
        "knowledge_points": ["知识点1", "知识点2", ...]
    }}
    """),
    ("user", "{input}")  # 使用"user"角色而不是"human"
])

@singleton_method
def build_extract_agent() -> CompiledStateGraph[GraphState] | None:
    """
    负责任务分析和解释的智能体
    :return:
    """

    model = os.getenv('EXTRACT_MODEL')

    if not model:
        agent = get_llm()
    else:
        agent = get_llm(model=model)

    return agent

async def async_extract_tool(text : str) -> dict:
    system_input = text
    extract_agent = build_extract_agent()
    extract_chain = EXTRACT_PROMPT | extract_agent
    response = await extract_chain.ainvoke({'input': system_input})
    response_text = response.content
    try:
        if '{' in response_text and '}' in response_text:
            json_start = response_text.find('{')
            json_end = response_text.rfind('}') + 1
            parsed = json.loads(response_text[json_start:json_end])
            return {
                'knowledge_points': parsed.get('knowledge_points', []),
                'difficulty': parsed.get('difficulty', '未知')
            }
        else:
            return {
                'knowledge_points': [],
                'difficulty': '未知'
            }
    except:
        return {
            'knowledge_points': [],
            'difficulty': '未知'
        }
