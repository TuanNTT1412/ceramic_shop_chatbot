"""Shared text and published-policy preparation."""

from hashlib import sha256
import re


def policy_sections(policies):
    sections = []
    for row in policies:
        assert row["policyId"] and row["publishedAt"] and row["content"].strip()
        version = sha256(row["content"].encode()).hexdigest()
        start = 0
        heading = ""
        number = 0
        in_fence = None
        lines = row["content"].splitlines(keepends=True)
        for i, line in enumerate([*lines, "## "]):
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if marker:
                char = marker[1][0]
                if in_fence == char:
                    in_fence = None
                elif in_fence is None:
                    in_fence = char
                continue
            header = re.match(r"^#{1,6} (.*)", line) if not in_fence else None
            if header is None and i < len(lines):
                continue
            body = "".join(lines[start:i]).strip()
            if body:
                number += 1
                sections.append({
                    "chunkId": f"POL-{row['code']}-{version[:12]}-{number:02d}",
                    "sourceId": row["code"], "policyId": row["policyId"],
                    "publishedAt": row["publishedAt"], "publicationSha256": version,
                    "headingPath": [h for h in (row["title"], heading) if h],
                    "text": body, "contextText": "", "contentType": "policy",
                    "locator": {"startLine": start + 1, "endLine": i},
                })
            if header is not None:
                heading = header[1].strip()
                start = i + 1
    return sections


def embedding_text(row):
    return "\n\n".join(p for p in (" › ".join(row["headingPath"]), row["text"], row["contextText"]) if p)


def split_piece(text):
    """Split near the midpoint at a paragraph, sentence or word boundary."""
    center = len(text) // 2
    for pattern in (r"\n\s*\n", r"(?<=[.?!])\s+", r"\s+"):
        matches = [m.end() for m in re.finditer(pattern, text) if len(text) // 4 < m.end() < len(text) * 3 // 4]
        if matches:
            center = min(matches, key=lambda index: abs(index - center))
            break
    return text[:center], text[center:]
