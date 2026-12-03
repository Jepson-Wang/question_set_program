"""
真实的 QuestionSetTool 经 tool_exec_node 执行：skill 白名单、画像注入、报错前缀。

不用假工具：假工具的 _arun(self, query) 会让 skill 作为多余参数被静默丢掉，抓不到回归。
"""
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from backend.agents.agent import react_agent
from backend.agents.agent.react_agent import _final_answer_from_observations, tool_exec_node
from backend.agents.tools import TOOL_MAP
from backend.agents.tools import question_set_tool as qst_module

PROFILE = "年级：七年级 | 学科：物理"


@pytest.fixture
def spies(monkeypatch):
    calls = {"extract": [], "generate": []}

    async def fake_extract(query):
        calls["extract"].append(query)
        return {"difficulty": "简单", "knowledge_points": ["x"]}

    async def fake_generate(payload):
        calls["generate"].append(payload)
        return {"result": "题\n答案：1"}

    monkeypatch.setattr(qst_module, "async_extract_tool", fake_extract)
    monkeypatch.setattr(qst_module, "async_question_set_tool", fake_generate)
    return calls


def _state(args):
    return {
        "action": "question_set_tool", "action_args": args, "user_id": 1, "session_id": 2,
        "profile_text": PROFILE, "messages": [], "round": 1, "tool_call_counts": {},
    }


def test_real_tool_is_registered_with_skill_required():
    tool = TOOL_MAP["question_set_tool"]
    assert isinstance(tool, qst_module.QuestionSetTool)
    schema = tool.args_schema.model_json_schema()
    assert "skill" in schema["required"]
    assert "profile_text" not in schema["properties"]
    assert "skill 参数" in tool.description


@pytest.mark.parametrize("args", [
    {"query": "题"},
    {"query": "题", "skill": ""},
    {"query": "题", "skill": "profile_schema"},
    {"query": "题", "skill": "rag_judge"},
    {"query": "题", "skill": "question_variant"},
], ids=["missing", "empty", "normal-skill", "internal-skill", "old-name"])
async def test_invalid_skill_is_rejected_without_calling_models(spies, args):
    out = await tool_exec_node(_state(args))
    content = out["messages"][-1].content
    assert content.startswith("【工具执行】skill 参数无效")
    assert "question_variant_science" in content, "报错要列出可选项"
    assert spies == {"extract": [], "generate": []}


async def test_valid_skill_reaches_generator_with_injected_profile(spies):
    out = await tool_exec_node(_state(
        {"query": "题", "skill": "question_variant_humanities", "profile_text": "模型伪造"}
    ))
    assert out["messages"][-1].content.startswith("【题目生成】已生成变式题")
    [payload] = spies["generate"]
    assert payload["skill"] == "question_variant_humanities"
    assert payload["profile_text"] == PROFILE, "画像以 state 为准，不接受模型填的"
    assert payload["input"] == "题"


@pytest.mark.parametrize("failure", ["error", "raise"])
async def test_generation_failures_use_internal_prefix(monkeypatch, failure):
    async def fake_extract(query):
        return {"difficulty": "简单", "knowledge_points": []}

    async def fake_generate(payload):
        if failure == "raise":
            raise RuntimeError("boom")
        return {"error": "生成题目未通过校验：x"}

    monkeypatch.setattr(qst_module, "async_extract_tool", fake_extract)
    monkeypatch.setattr(qst_module, "async_question_set_tool", fake_generate)
    out = await tool_exec_node(_state({"query": "题", "skill": "question_variant_science"}))
    assert out["messages"][-1].content.startswith("【工具执行】生成变式题失败")


async def test_whitelist_error_never_becomes_final_answer(spies):
    out = await tool_exec_node(_state({"query": "题", "skill": "nope"}))
    final = _final_answer_from_observations(out["messages"])
    assert "skill 参数无效" not in final
    assert "【工具执行】" not in final
    assert "没有得到有效结果" in final
