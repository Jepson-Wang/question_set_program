from typing import Type

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from backend.agents.skills import list_skills, load_skill


class LoadSkillInput(BaseModel):
    name: str = Field(description="要加载的 Skill 名，必须在可用 Skill 列表中")


class LoadSkillTool(BaseTool):
    name: str = "load_skill_tool"
    description: str = (
        "按需加载一个普通 Skill（能力包）的 SKILL.md 正文到上下文中。"
        "当用户的诉求命中某个普通 Skill 的触发词时，应先调用本工具拿到剧本，"
        "再据此决定下一步调用哪个业务工具或直接作答。"
        "清单里标注由某工具加载的出题剧本不能用本工具加载。"
    )
    args_schema: Type[BaseModel] = LoadSkillInput

    def _run(self, name: str) -> str:
        # 白名单：name 是模型给的，不校验就会被拼进文件路径，
        # 也会把 internal 的评审 prompt、出题剧本的正文带进主 Agent 的上下文
        public = {meta["name"]: meta for meta in list_skills()}
        meta = public.get(name)
        if meta is None:
            loadable = "、".join(n for n, m in public.items() if not m["loaded_by"])
            return f"【工具执行】Skill {name} 不存在，可加载的有：{loadable}"
        if meta["loaded_by"]:
            return (
                f"【工具执行】Skill {name} 由 {meta['loaded_by']} 加载，不要用 load_skill_tool；"
                f"调用 {meta['loaded_by']} 时把名字填进 skill 参数"
            )
        try:
            body = load_skill(name)
            return f"【Skill: {name}】已加载，以下内容即该 Skill 的完整剧本：\n{body}"
        except Exception as e:
            return f"【工具执行】Skill {name} 加载失败：{e}"

    async def _arun(self, name: str) -> str:
        return self._run(name)
