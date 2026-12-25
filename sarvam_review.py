import argparse
import sys
from pathlib import Path
from typing import List

from sarvamai import SarvamAI

from env_config import get_api_key

DEFAULT_MODEL = "sarvam-105b-conversations"
MAX_FILE_CHARS = 18000


def _read_files(paths: List[str]) -> str:
    sections: List[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            raise SystemExit(f"File not found: {raw_path}")
        content = path.read_text(encoding="utf-8", errors="replace")
        if len(content) > MAX_FILE_CHARS:
            content = content[:MAX_FILE_CHARS] + "\n# [truncated]"
        sections.append(f"=== FILE: {raw_path} ===\n{content}")
    return "\n\n".join(sections)


def ask_sarvam(prompt: str, files: List[str], error_text: str = "", model: str = DEFAULT_MODEL) -> str:
    parts = [f"Task:\n{prompt.strip()}"]
    if error_text.strip():
        parts.append(f"Error / Traceback:\n{error_text.strip()}")
    if files:
        parts.append(_read_files(files))

    client = SarvamAI(api_subscription_key=get_api_key())
    kwargs = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a senior software engineer reviewing and debugging code. "
                    "Be concise, concrete, and accurate. List real bugs or edge cases with "
                    "file/line references and minimal drop-in fixes. Do not invent issues."
                ),
            },
            {"role": "user", "content": "\n\n".join(parts)},
        ],
        "temperature": 0.2,
        "max_tokens": 4000 if model == DEFAULT_MODEL else 8000,
    }
    if model == "sarvam-105b":
        kwargs["reasoning_effort"] = "low"
    response = client.chat.completions(**kwargs)
    choice = response.choices[0]
    content = (choice.message.content or "").strip()
    if not content:
        raise RuntimeError(
            f"Sarvam AI returned empty content (finish_reason={choice.finish_reason}). "
            "Try fewer files or a shorter prompt."
        )
    return content


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask Sarvam 105B to review or debug project code.")
    parser.add_argument("files", nargs="*", help="Source files to include")
    parser.add_argument("-p", "--prompt", default="Find any real bugs, security issues, or edge cases and suggest minimal fixes.")
    parser.add_argument("-e", "--error", default="", help="Optional error message or traceback")
    parser.add_argument("--model", default=DEFAULT_MODEL, choices=["sarvam-105b-conversations", "sarvam-105b"])
    parser.add_argument("--stdin", action="store_true", help="Read error/traceback text from stdin")
    args = parser.parse_args()

    error_text = args.error
    if args.stdin and not error_text:
        error_text = sys.stdin.read()

    if not args.files and not error_text.strip():
        parser.error("Provide at least one file or --error text.")

    print(ask_sarvam(args.prompt, args.files, error_text, model=args.model))


if __name__ == "__main__":
    main()
