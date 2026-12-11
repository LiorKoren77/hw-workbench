"""On-demand agent skills.

Each skill lives in ``app/skills/<name>/SKILL.md`` with YAML-style front matter::

    ---
    name: cocotb-coverage-closure
    description: When to use this skill, in one or two sentences.
    ---
    <instructions>

Only the name and description go into the system prompt. The model calls the
``load_skill`` tool to read the full instructions when a task needs them, so
skills cost no tokens on unrelated requests.
"""

from dataclasses import dataclass
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str


def _split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Return (front-matter fields, body). Handles simple `key: value` lines only."""
    if not text.startswith("---"):
        return {}, text
    header, sep, body = text[3:].partition("\n---")
    if not sep:
        return {}, text
    fields: dict[str, str] = {}
    for line in header.splitlines():
        key, colon, value = line.partition(":")
        if colon and key.strip():
            fields[key.strip()] = value.strip()
    return fields, body.lstrip("\n")


def _read_skill(skill_file: Path) -> Skill:
    fields, body = _split_front_matter(skill_file.read_text(encoding="utf-8"))
    return Skill(
        name=fields.get("name") or skill_file.parent.name,
        description=fields.get("description", ""),
        body=body.strip(),
    )


def discover_skills(skills_dir: Path = SKILLS_DIR) -> dict[str, Skill]:
    """All skills under skills_dir, keyed by name. Read from disk on each call so edits apply live."""
    if not skills_dir.is_dir():
        return {}
    skills = (_read_skill(f) for f in sorted(skills_dir.glob("*/SKILL.md")))
    return {s.name: s for s in skills}


def skills_index(skills_dir: Path = SKILLS_DIR) -> str:
    """System-prompt section listing available skills, or "" when there are none."""
    skills = discover_skills(skills_dir)
    if not skills:
        return ""
    lines = [
        "## Skills",
        (
            "Specialized workflows are available. When a request matches a skill's description, "
            "call `load_skill` with its name BEFORE starting the work, then follow its instructions."
        ),
        "",
    ]
    lines += [f"- `{s.name}`: {s.description}" for s in skills.values()]
    return "\n".join(lines)


def load_skill(name: str, skills_dir: Path = SKILLS_DIR) -> Skill:
    skills = discover_skills(skills_dir)
    if name not in skills:
        available = ", ".join(skills) or "none"
        raise KeyError(f"Unknown skill '{name}'. Available skills: {available}")
    return skills[name]
