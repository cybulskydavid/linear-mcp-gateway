"""The skills Claude Code reads and the ones Codex reads are the same files."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLAUDE_SKILLS = ROOT / ".claude" / "skills"
CODEX_SKILLS = ROOT / ".agents" / "skills"


def _skills(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_codex_has_the_same_skills_as_claude_code() -> None:
    """Compares `.claude/skills/` with `.agents/skills/`, file by file, and names what differs."""
    claude, codex = _skills(CLAUDE_SKILLS), _skills(CODEX_SKILLS)

    assert claude, "no skills found in .claude/skills"
    differ = sorted(
        name for name in claude.keys() | codex.keys() if claude.get(name) != codex.get(name)
    )
    assert not differ, f"change both copies of these skills together: {differ}"


def test_each_skill_names_itself_and_says_when_to_use_it() -> None:
    """Reads each skill's front matter: Codex and Claude Code both need its name and description."""
    for skill in sorted(CLAUDE_SKILLS.glob("*/SKILL.md")):
        head = skill.read_text(encoding="utf-8").split("---")[1]
        fields = dict(line.split(":", 1) for line in head.strip().splitlines() if ":" in line)

        assert fields.get("name", "").strip() == skill.parent.name, skill
        assert fields.get("description", "").strip(), skill
