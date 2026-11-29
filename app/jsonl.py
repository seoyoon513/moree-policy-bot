"""JSONL 파일을 줄로 나누는 곳 하나.

str.splitlines()는 \\n 말고도 U+2028(줄 구분자)·U+0085·\\x0c 등에서도 줄을 나눈다. json.dumps(ensure_ascii=False)는
이 문자들을 이스케이프하지 않으므로, 디스코드 메시지에 섞여 온 U+2028이 기록 안에 있으면 한 줄이 둘로 쪼개져
'깨진 줄'로 버려진다 (원장 기록이 안 보이고, 논의 파일 정리 때는 메시지가 지워졌다). JSONL은 \\n으로만 나눈다.
"""
from __future__ import annotations

from pathlib import Path


def split_lines(text: str) -> list[str]:
    """\\n으로만 나눈 줄 (끝의 빈 줄 제외)."""
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def read_lines(path: str | Path) -> list[str]:
    return split_lines(Path(path).read_text(encoding="utf-8"))
