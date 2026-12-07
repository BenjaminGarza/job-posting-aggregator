"""Publish gate: fail if any tracked or staged file holds personal or out-of-scope content.

Run before every commit:
    python scripts/check_public.py

Scans every file git would publish (tracked plus untracked, minus .gitignore).
Exit code 1 lists each hit as path:line: pattern.
"""
from __future__ import annotations

import gzip
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELF = Path(__file__).resolve()

# Patterns are case-insensitive. Keep them specific enough that ordinary code passes.
DENY_PATTERNS: dict[str, str] = {
    "owner name": r"\bben(jamin)?[\s_.-]*garza\b|bengarza|benjisgarza",
    "owner first name in prose": r"\bBen(?:'s)?\b(?! *=)",
    "email address": r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|outlook|hotmail|icloud|proton)\.[a-z]{2,}",
    "phone number": r"\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b",
    "windows user path": r"[A-Za-z]:[\\/]+Users[\\/]",
    "home path": r"/c/Users/|/home/[a-z]+/",
    "api key": r"\bsyn_[A-Za-z0-9]{8,}|SYNTHETIC_API_KEY\s*[=:]\s*\S+",
    "private file names": r"master_resume|candidate_profile|Application_Tracker|Form_Filling|tailored_resumes|cover_letter",
    "employment details": r"ChimeraForge|HughesNet|ArcSmart|ATR International|HomeArts",
    "mail integration": r"\bgmail\b",
    "application automation": r"apply[_ -]?agent|application[_ -]agent|auto[_ -]?submit|submit gate|fill(?:ing)?[_ -]form|form[_ -]fill|easy[_ -]apply|one[_ -]click apply",
    "finder and orchestration": r"llm_finder|lead_orchestrator|harvest_ingest|trigger_queue|sweep_reports",
}

# Neutral terminology rule: these terms must not appear in new code or docs.
TERMINOLOGY = {
    "use 'natural' instead": r"human-like|humanlike",
    "use 'profile' or 'signature' instead": r"fingerprint",
    "use 'browser profile config' instead": r"\bstealth\b",
    "use 'invent' instead": r"\bfabricat",
}

TEXT_SUFFIXES = {".py", ".md", ".yaml", ".yml", ".json", ".txt", ".toml", ".cfg", ".ini", ".html", ".env", ".sh", ".ps1", ""}
COMPILED = {name: re.compile(p, re.IGNORECASE) for name, p in {**DENY_PATTERNS, **TERMINOLOGY}.items()}
# First-name check is case-sensitive so words like "benefit" pass.
COMPILED["owner first name in prose"] = re.compile(DENY_PATTERNS["owner first name in prose"])


def publishable_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    return [ROOT / line for line in out.splitlines() if line.strip()]


def read_text(path: Path) -> str | None:
    if path.suffix == ".gz":
        try:
            return gzip.decompress(path.read_bytes()).decode("utf-8", errors="replace")
        except OSError:
            return None
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def main() -> int:
    hits: list[str] = []
    for path in publishable_files():
        if path.resolve() == SELF or not path.is_file():
            continue
        text = read_text(path)
        if text is None:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, rx in COMPILED.items():
                if rx.search(line):
                    hits.append(f"{rel}:{lineno}: {name}: {line.strip()[:120]}")
    if hits:
        print(f"check_public: {len(hits)} hit(s)")
        print("\n".join(hits))
        return 1
    print("check_public: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
