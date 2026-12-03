"""Remove identifying details from text sent to an LLM."""

import re

PRIVATE = (
    r"(?i)\b[\w.%+-]+@[\w.-]+\.[a-z]{2,}\b",
    r"(?<!\w)(?:(?:\+?84|0)[ .-]?(?:\d[ .-]?){8,10}\d|\d{9,})(?![\w.])",
    r"(?i)\b(?:mã đơn(?: hàng)?|mã vận đơn|địa chỉ|số căn cước|số tài khoản)"
    r"\s*(?::|là)\s*[^!?\n;]+",
    r"(?i)\b(?:tôi tên|tên tôi là|họ tên(?: là)?)\s+[^,.!?\n;]+",
    r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4})\b",
    r"(?i)\b(?:ngày\s+)?\d{1,2}\s+tháng\s+\d{1,2}\s+năm\s+\d{4}\b",
    r"(?i)\b(?:sinh(?:\s+năm)?|tuổi)\s+\d{4}\b",
    r"(?i)\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b",
)


def redact(text):
    for pattern in PRIVATE:
        text = re.sub(pattern, "[đã ẩn]", text)
    return text
