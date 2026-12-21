"""Built-in skills read API (Step 6 enabler).

``GET /api/v2/skills`` enumerates the read-only built-in skills directory and
returns each skill's name, canonical read-only path, frontmatter description
(parsed safely — no eval), and full ``SKILL.md`` content.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter

from ovo_server.agent.skills_loader import (
    BUILTIN_SKILLS_DIR,
    BUILTIN_SKILLS_ROUTE,
    list_builtin_skill_names,
)
from ovo_server.api.deps import Ctx
from ovo_server.api.schemas import SkillOut

router = APIRouter(prefix="/skills", tags=["skills"])

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.DOTALL)


def _parse_description(frontmatter: str) -> str:
    """Extract the ``description`` key from YAML-ish frontmatter without eval."""
    for line in frontmatter.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "description":
            return value.strip().strip('"').strip("'")
    return ""


def read_skill(name: str, root_dir: Path | None = None) -> SkillOut | None:
    """Read one built-in skill; None when its SKILL.md is missing/unreadable."""
    base = root_dir or BUILTIN_SKILLS_DIR
    skill_md = base / name / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError:
        return None

    description = ""
    match = _FRONTMATTER_RE.match(content)
    if match is not None:
        description = _parse_description(match.group(1))

    return SkillOut(
        name=name,
        path=f"{BUILTIN_SKILLS_ROUTE.rstrip('/')}/{name}/SKILL.md",
        description=description,
        content=content,
        read_only=True,
    )


@router.get("", response_model=list[SkillOut])
async def list_skills(ctx: Ctx) -> list[SkillOut]:
    """All built-in skills (read-only) with descriptions and content."""
    skills: list[SkillOut] = []
    for name in list_builtin_skill_names(BUILTIN_SKILLS_DIR):
        skill = read_skill(name)
        if skill is not None:
            skills.append(skill)
    return skills
