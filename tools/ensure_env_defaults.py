"""
Ensures production/local .env never stays pinned to legacy free-trial limits (< 8).
Preserves any higher configured value (e.g. 10, 12) and handles CRLF, whitespace, and inline comments.
"""

from pathlib import Path
import re
import sys

MIN_FREE_TRIAL_QUESTIONS = 8
_LINE_RE = re.compile(r"(?m)^([ \t]*FREE_TRIAL_QUESTIONS[ \t]*=[ \t]*)(\d+)([ \t]*(?:#[^\r\n]*)?)$")


def upgrade_env_file(env_path: Path, min_free_trial: int = MIN_FREE_TRIAL_QUESTIONS) -> tuple[bool, int | None]:
    """
    Upgrades FREE_TRIAL_QUESTIONS in `env_path` to `min_free_trial` if set below it.
    Returns (changed, effective_value_or_None_if_unset).
    """
    if not env_path.exists():
        return False, None

    raw = env_path.read_text(encoding="utf-8")
    had_crlf = "\r\n" in raw
    normalized = raw.replace("\r\n", "\n")

    effective: list[int] = []

    def _replace(match: re.Match) -> str:
        prefix, val_str, suffix = match.group(1), match.group(2), match.group(3)
        current_val = int(val_str)
        target_val = max(min_free_trial, current_val)
        effective.append(target_val)
        return f"{prefix}{target_val}{suffix}"

    updated = _LINE_RE.sub(_replace, normalized)
    changed = updated != normalized
    if changed:
        out = updated.replace("\n", "\r\n") if had_crlf else updated
        env_path.write_text(out, encoding="utf-8")

    return changed, (effective[-1] if effective else None)


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".env")
    changed, effective = upgrade_env_file(target)
    if effective is None:
        print(f"[env-check] {target}: FREE_TRIAL_QUESTIONS not set (will default to {MIN_FREE_TRIAL_QUESTIONS})")
    elif changed:
        print(f"[env-check] {target}: upgraded FREE_TRIAL_QUESTIONS to {effective}")
    else:
        print(f"[env-check] {target}: FREE_TRIAL_QUESTIONS={effective} (already >= {MIN_FREE_TRIAL_QUESTIONS})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
