"""
出题生成模型拿到的 prompt：画像放在 system，不放在 HumanMessage；没有画像时剧本原样不变。
"""
from types import SimpleNamespace

from backend.agents.agent import question_set_agent
from backend.agents.agent.question_set_agent import async_question_set_tool, build_question_system_prompt
from backend.agents.skills import load_skill

SKILL = "question_variant_science"
PROFILE = "年级：七年级 | 学科：数学\n知识点掌握：函数=薄弱\n长期偏好：难度倾向=偏挑战"


def test_no_profile_keeps_skill_unchanged():
    assert build_question_system_prompt(SKILL, "") == load_skill(SKILL)


def test_profile_is_appended_with_usage_rules():
    prompt = build_question_system_prompt(SKILL, PROFILE)
    assert prompt.startswith(load_skill(SKILL))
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
        "skill": SKILL,
        "profile_text": PROFILE,
    })

    assert "error" not in result
    system, human = llm.messages
    assert PROFILE in system.content
    assert "函数" not in human.content
    assert "原题难度：简单" in human.content, "抽出来的是原题难度，不能写成「难度要求」压过画像偏好"


async def test_system_prompt_and_validator_follow_selected_skill(monkeypatch):
    """生成侧的剧本、validator 都来自所选 Skill，不是写死的那一份"""
    llm = _FakeLLM()
    monkeypatch.setattr(question_set_agent, "build_question_set_agent", lambda streaming=False: llm)
    used = []
    real = question_set_agent.run_validator
    monkeypatch.setattr(question_set_agent, "run_validator",
                        lambda name, text: (used.append(name), real(name, text))[1])

    await async_question_set_tool({
        "input": "x",
        "extract": {"difficulty": "简单", "knowledge_points": []},
        "skill": "question_variant_humanities",
    })

    assert llm.messages[0].content == load_skill("question_variant_humanities")
    assert "文科综合" in llm.messages[0].content
    assert used == ["question_variant_humanities"]


async def test_validator_of_selected_skill_is_applied(monkeypatch):
    """理科限 300 字、文综限 600 字：同一段 400 字输出，只有后者能通过"""
    long_text = "题" * 400 + "\n答案：A"
    llm = _FakeLLM()

    async def long_answer(messages):
        return SimpleNamespace(content=long_text)

    llm.ainvoke = long_answer
    monkeypatch.setattr(question_set_agent, "build_question_set_agent", lambda streaming=False: llm)
    base = {"input": "x", "extract": {"difficulty": "简单", "knowledge_points": []}}

    science = await async_question_set_tool({**base, "skill": "question_variant_science"})
    humanities = await async_question_set_tool({**base, "skill": "question_variant_humanities"})

    assert "error" in science
    assert "error" not in humanities
