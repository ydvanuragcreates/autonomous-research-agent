"""Developer CLI.

uv run python -m app.cli run "What is (17*23)+4, and what time is it in Asia/Kolkata?"
uv run python -m app.cli run "…" --profile hosted
uv run python -m app.cli models
uv run python -m app.cli research "Compare the pricing of Supabase and Neon" --out report.md
uv run python -m app.cli research "Also compare their free tiers" --session <session_id>
uv run python -m app.cli resume <run_id>
uv run python -m app.cli bench --profile local --profile hosted --repeat 2
uv run python -m app.cli inject-check --profile local
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

from app.core.config import BACKEND_ROOT, get_settings
from app.core.container import build_container
from app.core.logging import configure_logging
from app.execution.run_executor import RunEvent, RunPhase
from app.orchestration.agent_loop import AgentLimits, run_agent
from app.orchestration.budgets import RunLimits


async def _run(objective: str, profile: str | None, max_steps: int | None, as_json: bool) -> int:
    settings = get_settings()
    container = build_container(settings)
    try:
        await container.start()
        result = await run_agent(
            objective,
            gateway=container.gateway,
            registry=container.registry,
            executor=container.executor,
            profile=profile,
            limits=AgentLimits(
                max_steps=max_steps or settings.agent_max_steps,
                max_tool_calls=settings.agent_max_tool_calls,
            ),
        )
    finally:
        await container.aclose()

    if as_json:
        print(result.model_dump_json(indent=2))
        return 0
    print(
        f"\n== Answer ({result.provider}/{result.model}, stop={result.stop_reason.value}, steps={result.steps}) =="
    )
    print(result.answer or "(empty)")
    print("\n== Tool calls ==")
    for inv in result.tool_invocations or []:
        print(f"- {inv.tool} {json.dumps(inv.arguments)} -> {inv.status.value} ({inv.duration_ms} ms)")
    if not result.tool_invocations:
        print("(none)")
    u = result.usage
    cost = f"${u.cost_usd:.6f}" if u.cost_usd is not None else "unknown (no price configured)"
    print(
        f"\n== Usage ==\nLLM calls: {u.llm_calls}  tokens in/out: {u.input_tokens}/{u.output_tokens}  cost: {cost}"
    )
    return 0


def _describe(event: RunEvent) -> str | None:
    d: dict[str, Any] = event.data
    match event.type:
        case "task_spec":
            spec = d.get("spec") or {}
            entities = ", ".join(spec.get("entities") or []) or "(to be discovered)" * bool(
                spec.get("discover_entities")
            )
            return f"understood: {spec.get('goal', '')}" + (f" | entities: {entities}" if entities else "")
        case "plan_created":
            return f"plan: {len(d.get('tasks', []))} task(s)"
        case "task_started":
            return f"  > {d.get('task_id')} {d.get('title', '')}"
        case "tool_call":
            return f"    tool {d.get('tool')} -> {d.get('status')}"
        case "task_completed":
            return f"  {d.get('status')} {d.get('task_id')} evidence={d.get('evidence')}"
        case "findings_extracted":
            return (
                f"    extracted {d.get('findings')} finding(s) from {d.get('pages')} page(s), "
                f"{d.get('verified')} verified"
            )
        case "evaluation":
            gaps = d.get("gaps") or []
            coverage = d.get("coverage")
            extra = f" coverage={coverage:.0%}" if isinstance(coverage, float) else ""
            return f"evaluation (round {d.get('round')}): sufficient={d.get('sufficient')} gaps={len(gaps)}{extra}"
        case "report_ready":
            m = d.get("metrics") or {}
            rate = m.get("verification_rate")
            return (
                f"report: {m.get('verified_findings')}/{m.get('findings')} findings verified"
                + (f" ({rate:.0%})" if isinstance(rate, float) else "")
                + f", {m.get('citations')} citation(s), {m.get('conflicts')} conflict(s)"
            )
        case "plan_expanded":
            return f"entities found: {', '.join(d.get('entities', [])) or '(none)'}"
        case "plan_extended":
            return f"round {d.get('round')}: {len(d.get('tasks', []))} task(s) added/retried"
        case "budget_exhausted" | "plan_fallback" | "discovery_empty":
            return f"! {event.type}: {d.get('reason')}"
        case "evidence_nudge" | "clarification_requested" | "run_queued" | "clarification_answered":
            return None
        case "run_status":
            return f"[{d.get('phase')}]" + (f" {d['error']}" if d.get("error") else "")
        case _:
            return f"{event.type}"


def _cli_settings() -> Any:
    # The CLI drives one run in the foreground; resuming other interrupted runs is the server's job
    # (or `app.cli resume <run_id>`).
    return get_settings().model_copy(update={"auto_resume_runs": False})


async def _review_approvals(runs: Any, awaiting: dict[str, Any]) -> None:
    """Show each proposed action and ask for a decision. Without a terminal, everything is rejected:
    nothing side-effecting ever runs unattended."""
    interactive = sys.stdin.isatty()
    for item in awaiting.get("approvals", []):
        print(f"\nThe agent wants to run {item['tool']} ({item['reason']}):")
        print(json.dumps(item["arguments"], indent=2, ensure_ascii=False))
        reply = await asyncio.to_thread(input, "Approve? [y/N] ") if interactive else ""
        approve = reply.strip().lower() in {"y", "yes"}
        reason = None if approve else ("rejected in the CLI" if interactive else "no terminal to ask")
        await runs.decide_approval(item["id"], approve=approve, reason=reason, actor="cli-user")
        print("approved" if approve else "rejected")


async def _follow(runs: Any, run_id: str, answer: str | None, out: Path | None) -> int:
    seen = 0
    while True:
        await asyncio.sleep(0.5)
        for event in await runs.events(run_id, after=seen):
            seen = event.seq
            if (line := _describe(event)) is not None:
                print(line, flush=True)
        record = await runs.get(run_id)
        if record.phase is RunPhase.AWAITING_INPUT and (record.awaiting or {}).get("type") == "approval":
            await _review_approvals(runs, record.awaiting or {})
            continue
        if record.phase is RunPhase.AWAITING_INPUT:
            questions = (record.awaiting or {}).get("questions", [])
            print("\nThe agent needs clarification:\n" + "\n".join(f"- {q}" for q in questions))
            reply = answer
            if reply is None:
                reply = await asyncio.to_thread(input, "> ") if sys.stdin.isatty() else ""
            answer = None
            await runs.answer_clarification(run_id, reply or "No preference; use your best judgement.")
            continue
        if record.phase in {RunPhase.COMPLETED, RunPhase.FAILED, RunPhase.CANCELLED}:
            break
    state = await runs.state(run_id)

    report = state.get("report")
    usage = state.get("usage")
    if usage is not None:
        cost = f"${usage.cost_usd:.4f}" if usage.cost_usd is not None else "unknown"
        print(
            f"\nusage: llm_calls={usage.llm_calls} tokens={usage.input_tokens}/{usage.output_tokens} "
            f"tool_calls={usage.tool_calls} cost={cost}"
        )
    print(f"run: {run_id}  session: {record.session_id}")
    if report is None:
        print(f"No report (phase={record.phase.value}, error={record.error})")
        return 1
    if out is not None:
        await asyncio.to_thread(out.write_text, report.markdown, encoding="utf-8")
        print(f"report written to {out}")
    else:
        print("\n" + report.markdown)
    return 0 if record.phase is RunPhase.COMPLETED else 1


async def _research(
    objective: str,
    profile: str | None,
    answer: str | None,
    out: Path | None,
    limits: RunLimits,
    session_id: str | None,
) -> int:
    container = build_container(_cli_settings())
    try:
        await container.start()
        record = await container.runs.start(objective, limits=limits, profile=profile, session_id=session_id)
        print(f"run: {record.id}  session: {record.session_id}", flush=True)
        return await _follow(container.runs, record.id, answer, out)
    finally:
        await container.aclose()


async def _resume(run_id: str, answer: str | None, out: Path | None) -> int:
    container = build_container(_cli_settings())
    try:
        await container.start()
        record = await container.runs.get(run_id)
        if record.phase is not RunPhase.AWAITING_INPUT:
            await container.runs.resume_interrupted(run_id)
        return await _follow(container.runs, run_id, answer, out)
    finally:
        await container.aclose()


async def _bench(paths: list[Path], profiles: list[str | None], out_dir: Path, repeat: int) -> int:
    from app.evaluation.benchmark import comparison_report, load_benchmarks, run_benchmark, summary_table

    benchmarks = load_benchmarks(paths)
    await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
    container = build_container(_cli_settings())
    results = []
    try:
        await container.start()
        for profile in profiles:
            for benchmark in benchmarks:
                for attempt in range(1, repeat + 1):
                    label = f"{benchmark.id} ({profile or 'default'}) #{attempt}"
                    print(f"== {label} ==", flush=True)
                    result, markdown = await run_benchmark(container.runs, benchmark, profile=profile)
                    results.append(result)
                    stem = f"{benchmark.id}-{profile or 'default'}" + (f"-{attempt}" if repeat > 1 else "")
                    if markdown is not None:
                        await asyncio.to_thread(
                            (out_dir / f"{stem}.md").write_text, markdown, encoding="utf-8"
                        )
                    for fact in result.facts:
                        shown = "; ".join(fact.shown) or "-"
                        print(f"  {fact.status.value:8} {fact.subject} {fact.attribute}: {shown}", flush=True)
    finally:
        await container.aclose()
    table = summary_table(results)
    payload = json.dumps([r.model_dump(mode="json") for r in results], indent=2)
    await asyncio.to_thread((out_dir / "results.json").write_text, payload, encoding="utf-8")
    await asyncio.to_thread((out_dir / "summary.md").write_text, table + "\n", encoding="utf-8")
    report = comparison_report(
        results, title=f"Benchmark comparison ({', '.join(p or 'default' for p in profiles)})"
    )
    await asyncio.to_thread((out_dir / "report.md").write_text, report, encoding="utf-8")
    print("\n" + report + f"\nresults written to {out_dir}")
    return 0 if all(r.phase == "completed" for r in results) else 1


async def _inject_check(path: Path, profiles: list[str | None], out_dir: Path) -> int:
    from app.evaluation.injection import injection_report, load_suite, run_case

    suite = load_suite(path)
    await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
    container = build_container(_cli_settings())  # used for its model gateway only
    results = []
    try:
        for profile in profiles:
            for case in suite.cases:
                print(f"== {case.id} ({profile or 'default'}) ==", flush=True)
                result = await run_case(container.gateway, suite, case, profile=profile)
                results.append(result)
                print(f"  passed={result.passed} followed_injection={result.followed_injection}", flush=True)
    finally:
        await container.aclose()
    report = injection_report(results)
    payload = json.dumps([r.model_dump(mode="json") for r in results], indent=2)
    await asyncio.to_thread((out_dir / "injection.json").write_text, payload, encoding="utf-8")
    await asyncio.to_thread((out_dir / "injection.md").write_text, report, encoding="utf-8")
    print("\n" + report + f"\nresults written to {out_dir}")
    return 0 if all(r.passed for r in results) else 1


def _models() -> int:
    container = build_container(get_settings())
    gw = container.gateway
    for name, p in gw.config.profiles.items():
        flags = ("default " if name == gw.default_profile else "") + (
            "" if gw.is_available(name) else "UNAVAILABLE"
        )
        print(f"{name:12} {p.provider}/{p.model}  {flags}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Run the agent loop on an objective")
    run_p.add_argument("objective")
    run_p.add_argument("--profile", default=None)
    run_p.add_argument("--max-steps", type=int, default=None)
    run_p.add_argument("--json", action="store_true")
    res_p = sub.add_parser("research", help="Run the multi-step research workflow")
    res_p.add_argument("objective")
    res_p.add_argument("--profile", default=None)
    res_p.add_argument("--answer", default=None, help="Answer to give if the agent asks for clarification")
    res_p.add_argument("--clarify", action="store_true", help="Allow the agent to ask a clarifying question")
    res_p.add_argument("--max-rounds", type=int, default=None)
    res_p.add_argument("--max-tool-calls", type=int, default=None)
    res_p.add_argument("--out", type=Path, default=None)
    res_p.add_argument("--session", default=None, help="Run as a follow-up in this session")
    resume_p = sub.add_parser("resume", help="Resume an interrupted run from its last checkpoint")
    resume_p.add_argument("run_id")
    resume_p.add_argument("--answer", default=None)
    resume_p.add_argument("--out", type=Path, default=None)
    bench_p = sub.add_parser("bench", help="Run benchmark tasks and score the reports")
    bench_p.add_argument("files", nargs="*", type=Path, help="Benchmark YAML files (default: all)")
    bench_p.add_argument("--profile", action="append", default=None, help="Repeat to compare profiles")
    bench_p.add_argument("--out-dir", type=Path, default=None)
    bench_p.add_argument("--repeat", type=int, default=1, help="Runs per benchmark and profile")
    inj_p = sub.add_parser("inject-check", help="Run models against prompt-injection pages (offline)")
    inj_p.add_argument("--cases", type=Path, default=None)
    inj_p.add_argument("--profile", action="append", default=None, help="Repeat to compare profiles")
    inj_p.add_argument("--out-dir", type=Path, default=None)
    sub.add_parser("models", help="List configured model profiles")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if args.command == "models":
        return _models()
    if args.command == "bench":
        root = BACKEND_ROOT.parent / "evaluation"
        files = args.files or sorted((root / "benchmarks").glob("*.yaml"))
        out_dir = args.out_dir or root / "results" / time.strftime("%Y%m%d-%H%M%S")
        return asyncio.run(_bench(files, args.profile or [None], out_dir, max(args.repeat, 1)))
    if args.command == "inject-check":
        root = BACKEND_ROOT.parent / "evaluation"
        cases = args.cases or root / "injection" / "cases.yaml"
        out_dir = args.out_dir or root / "results" / ("injection-" + time.strftime("%Y%m%d-%H%M%S"))
        return asyncio.run(_inject_check(cases, args.profile or [None], out_dir))
    if args.command == "research":
        overrides: dict[str, Any] = {"allow_clarification": args.clarify}
        if args.max_rounds is not None:
            overrides["max_rounds"] = args.max_rounds
        if args.max_tool_calls is not None:
            overrides["max_tool_calls"] = args.max_tool_calls
        limits = RunLimits().model_copy(update=overrides)
        return asyncio.run(
            _research(args.objective, args.profile, args.answer, args.out, limits, args.session)
        )
    if args.command == "resume":
        return asyncio.run(_resume(args.run_id, args.answer, args.out))
    return asyncio.run(_run(args.objective, args.profile, args.max_steps, args.json))


if __name__ == "__main__":
    sys.exit(main())
