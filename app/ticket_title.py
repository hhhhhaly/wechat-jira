"""Normalized Jira/Obsidian ticket titles."""

SEPARATOR = "/"


def _component(value: object) -> str:
    # Keep the four metadata separators unambiguous in a Markdown title.
    return " ".join(str(value or "").strip().split()).replace("/", "／")


def build_ticket_title(
    problem_description: object,
    factory: object,
    department: object,
    user_name: object,
    problem_max_chars: int = 50,
) -> str:
    """Build ``problem/factory/department/user`` for a Jira issue summary."""
    problem = _component(problem_description)
    if problem_max_chars > 0:
        problem = problem[:problem_max_chars]
    parts = [problem, _component(factory), _component(department), _component(user_name)]
    title = SEPARATOR.join(parts)
    # Jira Cloud summaries are capped at 255 characters. Preserve all four
    # sections by trimming the final user field when unusually long.
    if len(title) > 255:
        prefix = SEPARATOR.join(parts[:3]) + SEPARATOR
        parts[3] = parts[3][: max(1, 255 - len(prefix))]
        title = SEPARATOR.join(parts)
    return title
