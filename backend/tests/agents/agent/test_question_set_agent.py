"""
出题生成模型拿到的 prompt：画像放在 system，不放在 HumanMessage；没有画像时剧本原样不变。
"""
from types import SimpleNamespace

from backend.agents.agent import question_set_agent
from backend.agents.agent.question_set_agent import async_question_set_tool, build_question_system_prompt
from backend.agents.skills import load_skill

PROFILE = "年级：七年级 | 学科：数学\n知识点掌握：函数=薄弱\n长期偏好：难度倾向=偏挑战"


def test_no_profile_keeps_skill_unchanged():
    assert build_question_system_prompt("") == load_skill("question_variant")


def test_profile_is_appended_with_usage_rules():
    prompt = build_question_system_prompt(PROFILE)
    assert prompt.startswith(load_skill("question_variant"))
    assert PROFILE in prompt
    assert "不是本次的出题要求" in prompt
    assert "参考题的知识点和解题思路必须保持" in prompt
    assert "本次请求里有明确要求时按请求" in prompt


class _FakeLLM:
    def __init__(self):
        self.messages = None

    async def ainvoke(self, messages):
        self.messages = messages
        return SimpleNamespace(content="解方程\n解方程 3x+1=7\n答案：x=2")


async def test_profile_goes_to_system_not_human(monkeypatch):
    """放进 HumanMessage，模型会把「函数=薄弱」当成要出函数题"""
    llm = _FakeLLM()
    monkeypatch.setattr(question_set_agent, "build_question_set_agent", lambda streaming=False: llm)

    result = await async_question_set_tool({
        "input": "解方程 2x+9=5x-3",
        "extract": {"difficulty": "简单", "knowledge_points": ["一元一次方程"]},
        "profile_text": PROFILE,
    })

    assert "error" not in result
    system, human = llm.messages
    assert PROFILE in system.content
    assert "函数" not in human.content
    assert "原题难度：简单" in human.content, "抽出来的是原题难度，不能写成「难度要求」压过画像偏好"
