---
name: create-skill
description: Draft a reusable custom OpenOctopus skill under /workspace/skills for the user. Use when they want to capture a repeated workflow as a skill.
---

# Create a Custom Skill

Built-in skills live at `/ovo-skills/` and are **read-only** — read them as
examples, never edit them. Custom skills are drafted into the cloud workspace at
`/workspace/skills/<name>/SKILL.md`.

## Use ovo_create_skill_draft (HITL)

First unlock skill tools with `ovo_load_tool_group(group="skills")`.
Call `ovo_create_skill_draft(name, description, instructions)`:

- The write is **approval-gated**: the user must approve the action before the
  file is saved. Show the full draft content so the approval is informed.
- `name` — lowercase slug, 1–63 chars, must start with a letter or digit;
  letters, digits, `-` and `_` allowed (`^[a-z0-9][a-z0-9_-]{0,62}$`).
- `description` — one line, truncated to 200 chars. Write it so the agent knows
  *when* to load the skill; avoid vague phrasing.
- `instructions` — the Markdown body: step-by-step workflow, prerequisites,
  pitfalls, and what good output looks like.
- The tool generates the frontmatter (`name` + `description`), saves the file,
  and returns the created path `/workspace/skills/<name>/SKILL.md`.

## Drafting guidance

1. Ask what repetitive task the user wants to capture and when the agent should
   apply it.
2. Check existing skills first: built-ins via `ovo_list_self_config(kind="skills")`.
   Avoid duplicating an existing skill or colliding with its name.
3. Keep instructions concrete: numbered steps, exact tool names, expected
   inputs and outputs. A skill is a prompt, not code — keep secrets out and do
   not hard-code paths that may not exist.
4. Show the user the full draft, call `ovo_create_skill_draft`, and wait for the
   approval result. Report the returned path on success; relay the error
   (`invalid_skill_name`, `description_required`, or a workspace error) otherwise.

## After approval

- Confirm the saved path back to the user.
- Custom skills are read by the agent from `/workspace/skills/`; drafting again with
  the same name replaces the file at that path, which is how revisions work.
- Built-ins at `/ovo-skills/` stay untouched — custom skills never override them.
