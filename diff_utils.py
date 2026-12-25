import difflib
from typing import Dict, List


def compute_line_diff(original: str, proposed: str) -> Dict[str, object]:
    old_lines = original.splitlines()
    new_lines = proposed.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)

    rows: List[Dict[str, object]] = []
    additions = 0
    deletions = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                rows.append({
                    "type": "equal",
                    "old_line": i1 + offset + 1,
                    "new_line": j1 + offset + 1,
                    "text": old_lines[i1 + offset],
                })
        elif tag in ("delete", "replace"):
            for i in range(i1, i2):
                deletions += 1
                rows.append({
                    "type": "delete",
                    "old_line": i + 1,
                    "new_line": None,
                    "text": old_lines[i],
                })
            if tag == "replace":
                for j in range(j1, j2):
                    additions += 1
                    rows.append({
                        "type": "add",
                        "old_line": None,
                        "new_line": j + 1,
                        "text": new_lines[j],
                    })
        elif tag == "insert":
            for j in range(j1, j2):
                additions += 1
                rows.append({
                    "type": "add",
                    "old_line": None,
                    "new_line": j + 1,
                    "text": new_lines[j],
                })

    return {
        "additions": additions,
        "deletions": deletions,
        "has_changes": additions > 0 or deletions > 0,
        "rows": rows,
    }
