"""
Planner -> Researcher -> Writer -> Reviewer (-> Writer revisions) pipeline.

Every stage is an agent loop (agent.run_agent) with guardrails: step limit, allowed-tool list and a
cost cap shared across the whole run. Every tool call is logged.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import research
from agent import run_agent
from guardrails import Guardrails
from reviewer import SECTION_ORDER, _key, flag_remaining, merge_issues, parse_pack, render_sections, scan_pack
from roles import PLANNER_PROMPT, RESEARCHER_PROMPT, REVIEWER_PROMPT, WRITER_PROMPT
from toollog import ToolLog


class PipelineStopped(Exception):
    def __init__(self, stage: str, reason: str):
        super().__init__(f"{stage}: {reason}")
        self.stage, self.reason = stage, reason


@dataclass
class Config:
    brand: str
    audience: str = "general audience"
    tone: str = "friendly and clear"
    theme: str = ""
    max_cost_usd: float = 0.25
    max_revisions: int = 2
    research_steps: int = 6
    quiet: bool = False


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "brand"


def parse_json(text: str):
    text = re.sub(r"^```(?:json)?\s*", "", text.strip())
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                return None
    return None


def run_pipeline(cfg: Config, llm_factory, search_fn=None, out_dir: str = "output", log=print) -> dict:
    search_fn = search_fn or research.search_web_grounded
    iso = date.today().isocalendar()
    week = f"{iso[0]}-W{iso[1]:02d}"
    out = Path(out_dir) / f"{slug(cfg.brand)}-{week}"
    (out / "drafts").mkdir(parents=True, exist_ok=True)
    tool_log = ToolLog(out / "tool_calls.jsonl")
    research.reset()

    prices = Guardrails()
    spent = {"agent": 0.0}
    summary: dict = {"brand": cfg.brand, "week": week, "stages": [], "status": "running"}
    started = time.perf_counter()

    def search_cost() -> float:
        u = research.USAGE
        return (u["in"] * prices.price_in_per_million + u["out"] * prices.price_out_per_million) / 1_000_000

    def total_cost() -> float:
        return spent["agent"] + search_cost()

    def stage(name: str, role: str, prompt: str, task: str, tools: dict, max_steps: int) -> str:
        guard = Guardrails(
            max_steps=max_steps, max_cost_usd=cfg.max_cost_usd, cost_usd=total_cost(),
            allowed_tools=frozenset(tools), approval_required=frozenset(),
            approver=lambda tool, args: False, tool_hook=tool_log.hook(name), quiet=cfg.quiet,
        )
        before = guard.cost_usd
        llm = llm_factory(role, prompt, [tools[n] for n in sorted(tools)])
        log(f"\n=== {name.upper()} ===")
        t0 = time.perf_counter()
        result = run_agent(task, llm, tools, guard)
        spent["agent"] += guard.cost_usd - before
        summary["stages"].append({"stage": name, "steps": guard.steps,
                                  "seconds": round(time.perf_counter() - t0, 2),
                                  "stopped_by": result.stopped_by})
        if result.stopped_by:
            raise PipelineStopped(name, result.final_text)
        return result.final_text

    def finish(status: str, **extra) -> dict:
        summary.update(status=status, total_cost_usd=round(total_cost(), 6),
                       total_seconds=round(time.perf_counter() - started, 1),
                       tool_calls=len(tool_log.entries), output_dir=str(out), **extra)
        (out / "tool_log.md").write_text(tool_log.to_markdown(), encoding="utf-8")
        (out / "run_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return summary

    try:
        # ---------------- 1. PLANNER ----------------
        brief = (f"Brand: {cfg.brand}\nAudience: {cfg.audience}\nTone: {cfg.tone}\n"
                 f"Theme for this week: {cfg.theme or '(you choose)'}\nWeek: {week}")
        plan = parse_json(stage("plan", "planner", PLANNER_PROMPT, brief, {}, 2)) or {}
        questions = [str(q) for q in (plan.get("research_questions") or [])][:4] or [
            f"What does {cfg.brand} sell and who are its customers?",
            f"What are the latest news and product updates from {cfg.brand}?",
        ]
        plan["research_questions"] = questions
        (out / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")

        # ---------------- 2. RESEARCHER ----------------
        def search_web(query: str) -> str:
            """Search the public web and return findings with numbered [n] sources.

            Args:
                query: A specific, searchable question.
            """
            return search_fn(query)

        facts_text = stage(
            "research", "researcher", RESEARCHER_PROMPT,
            f"Brand: {cfg.brand}\nResearch questions:\n" + "\n".join(f"- {q}" for q in questions),
            {"search_web": search_web}, cfg.research_steps,
        )
        srcs = research.sources()
        valid_ids = set(range(1, len(srcs) + 1))
        sources_md = "\n".join(f"[{i}] {t} - {u}" for i, (t, u) in enumerate(srcs, 1)) or "(no sources found)"
        fact_sheet = f"{facts_text}\n\nSources:\n{sources_md}"
        (out / "fact_sheet.md").write_text(fact_sheet, encoding="utf-8")

        def get_fact(source_number: int) -> str:
            """Return a source's title, URL and the fact-sheet lines that cite it. Use it to verify a [n] citation.

            Args:
                source_number: The number n from a [n] citation.
            """
            n = int(source_number)
            if n not in valid_ids:
                return f"No source [{n}] exists. Valid sources: 1 to {len(srcs)}."
            title, uri = srcs[n - 1]
            lines = [ln for ln in facts_text.splitlines() if f"[{n}]" in ln]
            return f"Source [{n}]: {title} - {uri}\nFact-sheet lines citing it:\n" + ("\n".join(lines) or "(none)")

        # ---------------- 3. WRITER ----------------
        writer_task = (f"{brief}\n\nPLAN:\n{json.dumps(plan, indent=2, ensure_ascii=False)}\n\n"
                       f"FACT SHEET:\n{fact_sheet}")
        sections = parse_pack(stage("write-1", "writer", WRITER_PROMPT, writer_task, {}, 2))

        # ---------------- 4. REVIEWER (+ revisions) ----------------
        rounds, approved, issues = [], False, []
        for rnd in range(1, cfg.max_revisions + 2):
            (out / "drafts" / f"draft_round{rnd}.md").write_text(render_sections(sections), encoding="utf-8")
            scan_issues = scan_pack(sections, valid_ids)
            review_text = stage(
                f"review-{rnd}", "reviewer", REVIEWER_PROMPT,
                f"CONTENT PACK:\n{render_sections(sections)}\n\nFACT SHEET:\n{fact_sheet}",
                {"get_fact": get_fact}, 8,
            )
            data = parse_json(review_text) or {}
            llm_issues = [
                {"section": str(i.get("section", "")).upper(), "claim": str(i.get("claim", "")),
                 "problem": str(i.get("problem", "not_supported")), "fix": str(i.get("fix", "")), "source": "llm"}
                for i in data.get("issues", []) if isinstance(i, dict)
            ]
            issues = merge_issues(scan_issues, llm_issues)
            rounds.append({"round": rnd, "issues": issues})
            log(f"Reviewer round {rnd}: {len(issues)} issue(s) caught "
                f"({len(scan_issues)} by source scan, {len(llm_issues)} by reviewer model)")
            if not issues:
                approved = True
                break
            if rnd > cfg.max_revisions:
                break
            issue_lines = "\n".join(f"- [{i['section']}] {i['problem']}: \"{i['claim']}\" -> {i['fix']}" for i in issues)
            sections = parse_pack(stage(
                f"write-{rnd + 1}", "writer", WRITER_PROMPT,
                f"{writer_task}\n\nYOUR PREVIOUS DRAFT:\n{render_sections(sections)}\n\n"
                f"REVIEWER ISSUES TO FIX:\n{issue_lines}\n\n"
                "Rewrite the whole pack. For each issue add a correct [n] from the fact sheet if a source "
                "supports the claim, otherwise remove or soften the claim.",
                {}, 2,
            ))

        # ---------------- 5. OUTPUTS ----------------
        final_sections = sections if approved else flag_remaining(sections, issues)
        _write_pack(out, cfg, week, final_sections, sources_md, approved, rounds)
        _write_review_report(out, rounds, approved)
        return finish("approved" if approved else "needs_human_review",
                      review_rounds=len(rounds), issues_caught_per_round=[len(r["issues"]) for r in rounds],
                      remaining_issues=len(issues) if not approved else 0)

    except PipelineStopped as stop:
        log(f"\nPipeline stopped at '{stop.stage}': {stop.reason}")
        return finish("stopped_by_guardrail", stopped_at=stop.stage, reason=stop.reason)


def _write_pack(out: Path, cfg: Config, week: str, sections: dict, sources_md: str, approved: bool, rounds: list):
    status = ("APPROVED: the reviewer found no unsourced claims in the final round." if approved
              else "NEEDS HUMAN REVIEW: some claims are still flagged with ⚠️ below.")
    caught = " -> ".join(str(len(r["issues"])) for r in rounds)
    titles = {"BLOG POST": "Blog post", "SOCIAL POST 1": "Social post 1", "SOCIAL POST 2": "Social post 2",
              "SOCIAL POST 3": "Social post 3", "NEWSLETTER": "Newsletter"}
    parts = [f"# Weekly content pack: {cfg.brand} ({week})", "",
             f"**Status:** {status}", f"**Issues caught per review round:** {caught}", ""]
    for name in SECTION_ORDER:
        if name in sections:
            parts += [f"## {titles[name]}", "", sections[name], ""]
    parts += ["## Sources", "", sources_md, "",
              "_Citation markers like [1] are kept so every claim can be checked. Remove them before posting._"]
    (out / "content_pack.md").write_text("\n".join(parts) + "\n", encoding="utf-8")


def _write_review_report(out: Path, rounds: list, approved: bool) -> None:
    lines = ["# Reviewer report: claims caught", ""]
    for idx, r in enumerate(rounds):
        nxt = {_key(i) for i in rounds[idx + 1]["issues"]} if idx + 1 < len(rounds) else None
        lines += [f"## Round {r['round']}: {len(r['issues'])} issue(s)", ""]
        if not r["issues"]:
            lines += ["No issues. Pack approved.", ""]
            continue
        lines += ["| Section | Problem | Caught by | Claim | Required fix | After revision |", "|---|---|---|---|---|---|"]
        for i in r["issues"]:
            if nxt is None:
                after = "still open" if not approved else "-"
            else:
                after = "still flagged" if _key(i) in nxt else "fixed (no longer flagged)"
            claim = (i["claim"] or "(section)").replace("|", "/").replace("\n", " ")
            lines.append(f"| {i['section']} | {i['problem']} | {i['source']} | {claim} | "
                         f"{i['fix'].replace('|', '/')} | {after} |")
        lines.append("")
    (out / "reviewer_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
