import os

from backend.agents.agent.get_llm import get_llm
from backend.agents.agent.scope import OUT_OF_SCOPE_REPLY, SCOPE_SUBJECTS
from langchain_core.prompts import ChatPromptTemplate

from backend.core.config import load_env

from backend.core.single_tool import singleton_method
from backend.middleware.logging import get_logger

logger = get_logger(__name__)

load_env()

COMMON_PROMPT = ChatPromptTemplate.from_messages([
    # 范围限制在这里再写一遍：ReAct 层判断失误、把越界问题转过来时，这里是第二道关。
    # 拒答文案里不能出现花括号，否则会被 ChatPromptTemplate 当成模板变量。
    ("system", f"""你是 K12 学科解题助手，只解答{SCOPE_SUBJECTS}这些学科的问题，负责：
        - 提供解题步骤、思路、方法、答案
        - 解释知识点、难度、考点、易错点
        - 解答题目相关疑问
        - 回答应该简练，避免使用复杂的词汇
        - 回答清晰易懂，不生成新题目。
        编程、软件开发以及与上述学科学习无关的问题，不作任何解答，只回复：{OUT_OF_SCOPE_REPLY}"""),
    ("user", "{input}")
])

@singleton_method
def build_common_agent(streaming: bool = False) :
    """
    负责其他一般性回答
    """
    model = os.getenv('COMMON_MODEL')
    if not model:
        agent = get_llm(streaming=streaming)
    else:
        agent = get_llm(model=model, streaming=streaming)
    return agent

async def async_common_tool(text: str) -> str:
    common_agent = build_common_agent(streaming=True)
    common_chain = COMMON_PROMPT | common_agent
    response = await common_chain.ainvoke({'input': text})
    return response.content
