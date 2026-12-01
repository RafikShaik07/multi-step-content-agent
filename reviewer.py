"""
Pack parsing and the deterministic part of the reviewer.

scan_pack() always runs (it does not depend on the model behaving), and finds:
  - no_source          : a claim-like sentence (number, %, year, 'largest', 'study'...) with no [n]
  - invalid_citation   : a [n] that does not exist in the source list
  - missing_section    : a required section is missing or empty
The LLM reviewer then adds 'not_supported' issues (a [n] that does not back up the claim).
"""
from __future__ import annotations

import re

SECTION_ORDER = ["BLOG POST", "SOCIAL POST 1", "SOCIAL POST 2", "SOCIAL POST 3", "NEWSLETTER"]

HEADER_RE = re.compile(r"(?im)^#{1,2}\s*(BLOG POST|SOCIAL POST [123]|NEWSLETTER)\s*:?\s*$")
CITE_RE = re.compile(r"\[(\d+)\]")
ONLY_CITES_RE = re.compile(r"^(\[\d+\])+[.!?]?$")
CLAIM_RE = re.compile(
    r"\d+(\.\d+)?\s?%|[$₹€£]\s?\d|\b(19|20)\d{2}\b|\b\d{2,}(,\d{3})*(\.\d+)?\b"
    r"|\b(first\s+(to|ever|company|platform|brand)|largest|biggest|leading|leader|most popular|"
    r"best-selling|fastest|number one|millions?|billions?|thousands?|study|studies|survey|"
    r"according to|research (shows|found)|proven|guarantee[sd]?|award-winning|trusted by)\b",
    re.I,
)
BAD_PROBLEMS = {"no_source", "invalid_citation", "not_supported", "overclaim", "missing_section"}


def parse_pack(md: str) -> dict[str, str]:
    md = re.sub(r"(?m)^```(?:markdown|md)?\s*$", "", md)
    matches = list(HEADER_RE.finditer(md))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(md)
        sections[m.group(1).upper()] = md[m.end():end].strip()
    return sections


def render_sections(sections: dict[str, str]) -> str:
    return "\n\n".join(f"# {name}\n\n{sections[name]}" for name in SECTION_ORDER if name in sections) + "\n"


def split_sentences(text: str) -> list[str]:
    pieces = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", text) if p.strip()]
    merged: list[str] = []
    for p in pieces:  # a lone "[1]." belongs to the sentence before it
        if merged and ONLY_CITES_RE.match(p):
            merged[-1] += " " + p
        else:
            merged.append(p)
    return merged


def scan_pack(sections: dict[str, str], valid_ids: set[int]) -> list[dict]:
    issues: list[dict] = []
    for name in SECTION_ORDER:
        text = sections.get(name, "").strip()
        if not text:
            issues.append({"section": name, "claim": "", "problem": "missing_section", "source": "scan",
                           "fix": f"Write the '{name}' section."})
            continue
        for sentence in split_sentences(text):
            cites = [int(c) for c in CITE_RE.findall(sentence)]
            bad = [c for c in cites if c not in valid_ids]
            if bad:
                issues.append({"section": name, "claim": sentence, "problem": "invalid_citation",
                               "source": "scan",
                               "fix": f"Source {bad} does not exist. Use a valid source number or remove the claim."})
            elif not cites and CLAIM_RE.search(sentence):
                issues.append({"section": name, "claim": sentence, "problem": "no_source", "source": "scan",
                               "fix": "Add a [n] citation from the fact sheet, or remove or soften the claim."})
    return issues


def _key(issue: dict) -> tuple:
    return issue["section"], issue["claim"].strip().lower()[:60]


def merge_issues(*groups: list[dict]) -> list[dict]:
    seen, merged = set(), []
    for group in groups:
        for issue in group:
            if _key(issue) not in seen:
                seen.add(_key(issue))
                merged.append(issue)
    return merged


def flag_remaining(sections: dict[str, str], issues: list[dict]) -> dict[str, str]:
    """Mark claims that are still unsourced after the last review, so nothing slips through silently."""
    flagged = dict(sections)
    for issue in issues:
        claim, name = issue.get("claim", ""), issue["section"]
        if claim and name in flagged and issue["problem"] in BAD_PROBLEMS:
            flagged[name] = flagged[name].replace(
                claim, f"{claim} ⚠️ [REVIEWER: {issue['problem']}]", 1
            )
    return flagged
