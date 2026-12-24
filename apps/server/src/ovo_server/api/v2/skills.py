"""Built-in skills read API (Step 6 enabler).

``GET /api/v2/skills`` enumerates the read-only built-in skills directory and
returns each skill's name, canonical read-only path, frontmatter description
(parsed safely — no eval), and full ``SKILL.md`` content.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from fastapi import APIRouter

from ovo_server.agent.skills_loader import (
    BUILTIN_SKILLS_DIR,
    BUILTIN_SKILLS_ROUTE,
    list_builtin_skill_names,
)
from ovo_server.api.deps import Ctx
from ovo_server.api.schemas import SkillFileOut, SkillOut

router = APIRouter(prefix="/skills", tags=["skills"])

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.DOTALL)


def _parse_description(frontmatter: str) -> str:
    """Extract the ``description`` key from YAML frontmatter via ``yaml.safe_load``."""
    try:
        parsed = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    desc = parsed.get("description")
    return str(desc).strip() if desc is not None else ""


def read_skill(name: str, root_dir: Path | None = None) -> SkillOut | None:
    """Read one built-in skill; None when its SKILL.md is missing/unreadable.

    v2.1: the response carries a recursive ``files`` tree — the entry
    ``SKILL.md`` (``is_entry=True``) plus every ``references/**/*.md`` file
    sorted by relative path. ``content`` keeps the SKILL.md text so existing
    clients are unaffected.
    """
    base = root_dir or BUILTIN_SKILLS_DIR
    skill_dir = base / name
    skill_md = skill_dir / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError:
        return None

    description = ""
    match = _FRONTMATTER_RE.match(content)
    if match is not None:
        description = _parse_description(match.group(1))

    route = BUILTIN_SKILLS_ROUTE.rstrip("/")
    files: list[SkillFileOut] = [
        SkillFileOut(
            relative_path="SKILL.md",
            path=f"{route}/{name}/SKILL.md",
            content=content,
            is_entry=True,
        )
    ]
    references_dir = skill_dir / "references"
    if references_dir.is_dir():
        for md_path in sorted(references_dir.rglob("*.md"), key=lambda p: p.as_posix()):
            try:
                ref_content = md_path.read_text(encoding="utf-8")
            except OSError:
                continue
            relative = md_path.relative_to(skill_dir).as_posix()
            files.append(
                SkillFileOut(
                    relative_path=relative,
                    path=f"{route}/{name}/{relative}",
                    content=ref_content,
                )
            )

    return SkillOut(
        name=name,
        path=f"{route}/{name}/SKILL.md",
        description=description,
        content=content,
        read_only=True,
        files=files,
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
