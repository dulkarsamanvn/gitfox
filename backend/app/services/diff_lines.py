"""Map validated unified-diff patches to new-side line numbers and text."""

import re
from dataclasses import dataclass

_HUNK_HEADER = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@")


@dataclass(frozen=True)
class PatchLines:
    added: frozenset[int]
    """New-side line numbers of added lines."""
    text: tuple[str, ...]
    """Content of every added, deleted, and context line, without its diff marker."""


def map_patch(patch: str) -> PatchLines:
    """Read a patch already accepted by diff selection; unknown lines are ignored."""
    added: set[int] = set()
    text: list[str] = []
    new_line: int | None = None
    for raw_line in patch.split("\n"):
        line = raw_line.removesuffix("\r")
        header = _HUNK_HEADER.match(line)
        if header is not None:
            new_line = int(header.group(1))
            continue
        if new_line is None or not line or line.startswith("\\"):
            continue
        marker, content = line[0], line[1:]
        if marker == "+":
            added.add(new_line)
            new_line += 1
        elif marker == " ":
            new_line += 1
        elif marker != "-":
            continue
        text.append(content)
    return PatchLines(added=frozenset(added), text=tuple(text))
