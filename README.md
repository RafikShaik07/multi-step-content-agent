# Multi-Step Content Agent

A team of four AI agents that produces a **weekly content pack** for a brand: a blog draft, 3 social posts and a newsletter. A reviewer checks every claim and catches anything without a source. Every tool call is logged.

```
Planner -> Researcher -> Writer -> Reviewer -> (Writer revises) -> Reviewer ... -> final pack
```

| Role | Job | Tools it may use |
|---|---|---|
| **Planner** | Picks the week's theme, key messages, research questions and the outline | none |
| **Researcher** | Searches the web and writes a fact sheet with numbered sources | `search_web` |
| **Writer** | Writes the pack using only facts from the fact sheet, citing each as `[n]` | none |
| **Reviewer** | Checks every claim and citation and sends the pack back if anything is wrong | `get_fact` |

## How the reviewer catches claims without a source
The reviewer works in two layers, so it does not depend on the model behaving:
1. **Source scan (code, always runs):** flags any claim-like sentence (numbers, percentages, years, "largest", "study"...) that has no `[n]` citation (`no_source`), any citation to a source that does not exist (`invalid_citation`), and any missing section.
2. **Reviewer model (agent):** calls `get_fact(n)` to read each cited source and flags claims the source does not actually support (`not_supported`) or overstates (`overclaim`).

Issues go back to the writer, who must fix or remove each claim. This repeats for up to 2 revisions. Anything still unsourced at the end is marked with a `⚠️` in the final pack and the status becomes `NEEDS HUMAN REVIEW`, so nothing slips through silently.

## Logging
Every tool call (including blocked ones) is written to `tool_calls.jsonl` with time, stage, tool, arguments, result, status and duration. `tool_log.md` is the same log as a readable table. `reviewer_report.md` lists every claim the reviewer caught and whether it was fixed.

## Guardrails (from the previous quest)
Each stage runs with a step limit and an allowed-tool list, and the whole run shares one cost cap (`--max-cost`, default $0.25, estimated from token usage).

## Setup
```bash
pip install -r requirements.txt
cp .env.example .env          # add your GEMINI_API_KEY
```

## Run offline demo (no API key)
```bash
python demo.py
```
A scripted model plays all four roles and the reviewer catches 4 planted problems in round 1 (an unsourced statistic, a citation to a non-existent source, an unsourced year and an unsupported claim). A saved run is in `DEMO_OUTPUT.txt`. This is **test data, not a real content pack**.

## Run the real agent
```bash
python main.py --brand "Notion" --audience "students and early-career professionals" --tone "friendly, practical"
```
Options: `--theme "back to study routines"`, `--max-cost 0.15`, `--max-revisions 2`, `--out output`.

Results land in `output/<brand>-<year>-W<week>/`:

| File | Contents |
|---|---|
| `content_pack.md` | The final pack: blog, 3 social posts, newsletter, sources, review status |
| `tool_calls.jsonl` / `tool_log.md` | Every tool call logged |
| `reviewer_report.md` | Claims the reviewer caught, per round |
| `drafts/` | Draft after each writing round |
| `plan.json`, `fact_sheet.md` | Planner and researcher output |
| `run_summary.json` | Steps, cost, time and status per stage |

## Files
`main.py` (CLI), `pipeline.py` (the 4-stage flow), `roles.py` (prompts), `reviewer.py` (source scan), `agent.py` (agent loop), `guardrails.py`, `research.py` (cited search), `llm_gemini.py`, `toollog.py`, `demo.py`.

## Limits
- The reviewer reduces unsourced claims but cannot guarantee zero errors. Read the pack before publishing.
- The source scan is heuristic: it can miss claims phrased without numbers or keywords, and it may flag harmless sentences.
- Cost is an estimate from token counts. Google Search grounding may charge extra fees that are not included.
