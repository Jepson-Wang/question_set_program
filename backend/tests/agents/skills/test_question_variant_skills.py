"""
出题 Skill 的结构约束：按学科拆成四份，要覆盖全部服务学科、互不重叠，
触发词一致，且正文不会进到主 Agent 的上下文。
"""
from pathlib import Path

import pytest

from backend.agents.agent import react_agent
from backend.agents.agent.react_agent import build_react_system_prompt, filter_hint_skills
from backend.agents.agent.scope import SCOPE_SUBJECTS
from backend.agents.skills import (
    get_skill_list_prompt,
    get_skill_meta,
    list_skills,
    list_skills_loaded_by,
    load_skill_code,
    match_triggers,
)
from backend.agents.tools import TOOL_MAP

QUESTION_SKILLS = [
    "question_variant_science",
    "question_variant_chinese",
    "question_variant_english",
    "question_variant_humanities",
]
SKILLS_ROOT = Path(__file__).resolve().parents[3] / "agents" / "skills"


def test_loaded_by_list_is_exactly_the_four_skills():
    assert sorted(m["name"] for m in list_skills_loaded_by("question_set_tool")) == sorted(QUESTION_SKILLS)
    assert list_skills_loaded_by("no_such_tool") == []


def test_subjects_cover_scope_exactly_without_overlap():
    expected = set(SCOPE_SUBJECTS.split("、"))
    all_subjects = [s for n in QUESTION_SKILLS for s in get_skill_meta(n)["subjects"]]
    assert set(all_subjects) == expected, "学科集合要和服务范围一致：漏掉或多出都会被发现"
    assert len(all_subjects) == len(set(all_subjects)), "同一学科不能出现在两份剧本里"


@pytest.mark.parametrize("name", QUESTION_SKILLS)
def test_each_question_skill_is_well_formed(name):
    meta = get_skill_meta(name)
    assert meta["name"] == name == (SKILLS_ROOT / name).name
    assert meta["loaded_by"] == "question_set_tool"
    assert meta["visibility"] == "public"
    assert load_skill_code(name, "validator"), "必须带 validator"


def test_triggers_are_identical():
    triggers = {tuple(get_skill_meta(n)["triggers"]) for n in QUESTION_SKILLS}
    assert len(triggers) == 1 and next(iter(triggers))


def test_old_skill_is_gone():
    assert not (SKILLS_ROOT / "question_variant").exists()


@pytest.mark.parametrize("name", QUESTION_SKILLS)
def test_validator_requires_answer_and_limits_length(name):
    from backend.agents.skills.skill_runner import run_validator
    limit = 300 if name.endswith("science") else 600
    assert run_validator(name, "题\n答案：1")[0]
    assert not run_validator(name, "题目没有结论")[0]
    assert not run_validator(name, "题" * limit + "答案")[0]


# ---------- 主 Agent 侧的提示 ----------

def test_skill_list_prompt_has_separate_section_for_question_skills():
    prompt = get_skill_list_prompt()
    assert "出题剧本（不要用 load_skill_tool 加载）" in prompt
    assert "普通 Skill（用 load_skill_tool 加载）" in prompt
    head, _, tail = prompt.partition("## 出题剧本")
    for name in QUESTION_SKILLS:
        assert name in tail and name not in head
    assert "覆盖学科：数学、物理、化学、生物" in tail
    assert "profile_schema" in head and "profile_schema" not in tail


def test_hint_points_to_question_set_tool_not_load_skill():
    hints = match_triggers("帮我出个类似的")
    assert set(QUESTION_SKILLS) <= set(hints)
    prompt = build_react_system_prompt(hints)
    section = prompt.split("# 出题提示")[1]
    assert "question_set_tool" in section and "skill" in section
    for name in QUESTION_SKILLS:
        assert name in section
    assert "强烈建议本轮优先调用 `load_skill_tool`" not in prompt


def test_hint_dropped_once_question_tool_called():
    hints = match_triggers("帮我出个类似的")
    assert filter_hint_skills(hints, {}) == hints
    assert filter_hint_skills(hints, {"question_set_tool": 0}) == hints
    assert filter_hint_skills(hints, {"question_set_tool": 1}) == []
    # 普通 Skill 的命中不受影响
    assert filter_hint_skills(["profile_schema"], {"question_set_tool": 2}) == ["profile_schema"]
    prompt = build_react_system_prompt(filter_hint_skills(hints, {"question_set_tool": 1}))
    assert "# 出题提示" not in prompt


async def test_think_node_drops_hint_after_tool_called(monkeypatch):
    seen = {}

    class LLM:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            seen["system"] = messages[0].content
            from types import SimpleNamespace
            return SimpleNamespace(
                content='{"thought":"","action":"","action_args":{},"final_result":"好"}',
                tool_calls=[], invalid_tool_calls=[],
            )

    monkeypatch.setattr(react_agent, "get_llm", lambda *a, **kw: LLM())
    base = {
        "user_input": "出个类似的", "user_id": 1, "session_id": 1, "profile_text": "",
        "messages": [], "round": 0,
    }
    await react_agent.react_think_node({**base, "tool_call_counts": {}})
    assert "# 出题提示" in seen["system"]
    await react_agent.react_think_node({**base, "tool_call_counts": {"question_set_tool": 1}})
    assert "# 出题提示" not in seen["system"]


# ---------- load_skill_tool 不泄露正文 ----------

@pytest.mark.parametrize("name", QUESTION_SKILLS + ["rag_judge", "rag_structuring", "no_such_skill", "../loader"])
def test_load_skill_tool_refuses_non_public_or_tool_loaded(name):
    result = TOOL_MAP["load_skill_tool"]._run(name=name)
    assert result.startswith("【工具执行】")
    assert "# 角色" not in result and "skill:validator" not in result
    if name in QUESTION_SKILLS:
        assert "question_set_tool" in result and "skill 参数" in result
    else:
        assert "可加载的有" in result and "profile_schema" in result
        assert not any(q in result.split("可加载的有")[1] for q in QUESTION_SKILLS)


def test_load_skill_tool_still_loads_normal_skill():
    result = TOOL_MAP["load_skill_tool"]._run(name="profile_schema")
    assert result.startswith("【Skill: profile_schema】已加载")
    assert {m["name"] for m in list_skills() if not m["loaded_by"]} >= {"profile_schema", "session_digest"}
