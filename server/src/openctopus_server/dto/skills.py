"""Request/response models for the lightweight Skills management API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type SkillOrigin = Literal["builtin", "personal", "shared"]


class SkillModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SkillItem(SkillModel):
    name: str = Field(description="Skill display name; equals the SKILL.md folder name.")
    description: str = Field(description="One-line summary shown in the catalog and @mention hints.")
    group: str = Field(description="Group label used for compact disclosure and @group preloading.")
    always_on: bool = Field(description="True when the skill instructions are always injected.")
    origin: SkillOrigin = Field(description="Where the skill is stored: builtin, personal, or shared workspace.")
    path: str = Field(description="Workspace-relative SKILL.md path; shared skills are prefixed with /{workspace_ref}.")
    workspace_ref: str | None = Field(
        default=None, description="Shared workspace reference (name@suffix); null for builtin and personal skills."
    )
    editable: bool = Field(description="False for built-in skills, which are read-only release resources.")


class SkillListResponse(SkillModel):
    items: list[SkillItem]


class SkillDetailResponse(SkillItem):
    content: str = Field(description="Full SKILL.md text including YAML frontmatter.")
    etag: str | None = Field(default=None, description="Object ETag for conditional saves; null when unreadable.")


class SkillSaveRequest(SkillModel):
    description: str = Field(min_length=1, max_length=1024)
    group: str | None = Field(default=None, max_length=64)
    always_on: bool = False
    body: str = Field(default="", description="Markdown instructions body without frontmatter.")
    workspace_ref: str | None = Field(
        default=None,
        max_length=128,
        description="Shared workspace reference (name@suffix). Omit to save into the personal workspace.",
    )


class SkillSaveResponse(SkillModel):
    item: SkillItem
    etag: str | None = None
