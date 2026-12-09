"""Compare looking up a resolved incident in memory with investigating it through three sources."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

INCIDENT = "DEMO-271"
QUESTION = (
    "Investigate DEMO-271, the stale invoice previews incident. Which queue did the worker read instead of which "
    "expected queue? How was service restored, and what metric, threshold and duration verified recovery?"
)
SYSTEM = (
    "You are reviewing a resolved incident. Use confirmed evidence only. If the evidence gives you all "
    "the requested facts, answer directly. Otherwise use the research tools. Start with the incident ticket and "
    "follow its references for any missing facts. Never guess reference IDs. When you have the evidence, answer "
    "in three short lines labeled Cause, Mitigation, and Verification. In Cause, name the actual queue before the "
    "expected queue. Keep the queue names and metric name exact."
)
SUMMARY = (
    "Closed incident DEMO-271: invoice previews stayed stale after the preview worker read billing-archive instead "
    "of billing-live. Operators switched the worker back to billing-live and replayed the backlog. Recovery was "
    "verified when preview_lag_seconds stayed below 60 seconds for 10 consecutive minutes."
)
SOURCES = {
    "read_incident_ticket": (
        "Read a resolved incident ticket by incident ID, such as DEMO-271.",
        INCIDENT,
        "DEMO-271: stale invoice previews. The worker's queue change is in log LOG-419. "
        "Mitigation and the recovery check are in runbook RB-34.",
    ),
    "read_worker_log": (
        "Read the worker log event referenced by an incident ticket.",
        "LOG-419",
        "The invoice preview worker read billing-archive. The expected queue was billing-live.",
    ),
    "read_recovery_runbook": (
        "Read the mitigation and verification recorded in the incident runbook.",
        "RB-34",
        "Operators switched the worker back to billing-live and replayed the backlog. "
        "Recovery was verified when preview_lag_seconds stayed below 60 seconds for 10 consecutive minutes.",
    ),
}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {"reference": {"type": "string"}},
                "required": ["reference"],
            },
        },
    }
    for name, (description, _, _) in SOURCES.items()
]


def credentials(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.removeprefix("export ").split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    return values


def post(api: str, path: str, key: str, payload: dict, headers: dict | None = None) -> dict:
    request = Request(
        api + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urlopen(request, timeout=90) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"{path} returned HTTP {exc.code}.") from exc


def memory_tool(api: str, key: str, name: str, arguments: dict) -> dict:
    data = post(
        api,
        "/memory/mcp",
        key,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        {"Accept": "application/json"},
    )
    result = data["result"]
    if result.get("isError"):
        raise RuntimeError(result["content"][0]["text"])
    return result["structuredContent"]


def closed_incident_summary(api: str, key: str) -> str | None:
    reply = memory_tool(api, key, "memory_search", {"query": INCIDENT})
    return next(
        (
            row["text"]
            for row in reply["results"]
            if row["text"].startswith(f"Closed incident {INCIDENT}:")
            and "Operators " in row["text"]
            and "Recovery was verified " in row["text"]
        ),
        None,
    )


def seed(api: str, keys: dict[str, str]) -> None:
    if closed_incident_summary(api, keys["BOB_KEY"]):
        return
    receipt = memory_tool(
        api, keys["ALICE_KEY"], "memory_propose", {"kind": "fact", "scope": "workspace", "text": SUMMARY}
    )
    if receipt.get("state") not in {"accepted", "pending"}:
        raise RuntimeError(f"The incident proposal was {receipt['state']}.")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if closed_incident_summary(api, keys["BOB_KEY"]):
            return
        time.sleep(1)
    raise RuntimeError("Bob could not retrieve the incident summary after one minute.")


def score(answer: str) -> int:
    text = answer.lower()
    archive, live = text.find("billing-archive"), text.find("billing-live")
    cause = 0 <= archive < live
    mitigation = "billing-live" in text and "replay" in text and "backlog" in text
    threshold = bool(re.search(r"(?:below|under|less than|<)\s*60\b", text))
    duration = bool(re.search(r"\b(?:10|ten)\s+(?:consecutive\s+)?minutes\b", text))
    verification = "preview_lag_seconds" in text and threshold and duration
    return int(cause) + int(mitigation) + int(verification)


def research(call: dict) -> str:
    function = call["function"]
    arguments = json.loads(function["arguments"])
    source = SOURCES.get(function["name"])
    if source is not None and arguments.get("reference") == source[1]:
        return source[2]
    return "No record found. Use the incident ID or a reference returned by the ticket."


def run(api: str, key: str, model: str, with_memory: bool) -> dict:
    started = time.perf_counter()
    summary = closed_incident_summary(api, key) if with_memory else None
    question = f"{QUESTION}\n\nVerified incident summary:\n{summary}" if summary else QUESTION
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question}]
    called = []
    prompt_tokens = 0
    answer = ""
    for turn in range(1, 9):
        payload = {"model": model, "max_tokens": 240, "temperature": 0, "messages": messages}
        if summary is None:
            payload["tools"] = TOOLS
        data = post(
            api,
            "/chat/completions",
            key,
            payload,
            {"Otari-Memory": "off"},
        )
        prompt_tokens += data.get("usage", {}).get("prompt_tokens", 0)
        message = data["choices"][0]["message"]
        pending = message.get("tool_calls") or []
        if not pending:
            answer = message.get("content") or ""
            break
        messages.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": pending})
        for call in pending:
            called.append(call["function"]["name"])
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": research(call)})
    return {
        "seconds": time.perf_counter() - started,
        "research_tools": called,
        "model_turns": turn,
        "memory_lookups": int(with_memory),
        "memory_hit": summary is not None,
        "prompt_tokens": prompt_tokens,
        "score": score(answer),
        "answer": answer,
    }


def medians(rows: list[dict]) -> dict:
    return {
        "median_seconds": round(statistics.median(row["seconds"] for row in rows), 3),
        "median_research_calls": statistics.median(len(row["research_tools"]) for row in rows),
        "median_model_turns": statistics.median(row["model_turns"] for row in rows),
        "median_prompt_tokens": statistics.median(row["prompt_tokens"] for row in rows),
        "complete_answers": sum(row["score"] == 3 for row in rows),
        "memory_hits": sum(row["memory_hit"] for row in rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:8030/api/v1")
    parser.add_argument("--keys-file", type=Path, required=True)
    parser.add_argument("--model", default="ollama:qwen2.5:7b")
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--seed", action="store_true", help="Propose the synthetic incident summary once.")
    parser.add_argument("--output", type=Path, help="Write the answers and measurements as JSON.")
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error("--pairs must be positive")
    keys = credentials(args.keys_file)
    api = args.api.rstrip("/")
    if args.seed:
        seed(api, keys)
    if not closed_incident_summary(api, keys["BOB_KEY"]):
        parser.error("the incident summary is missing. Use --seed on a test workspace with memory enabled.")

    for mode in (False, True):  # Warm both paths before measuring.
        warmup = run(api, keys["BOB_KEY"], args.model, mode)
        if warmup["memory_hit"] != mode:
            raise RuntimeError(f"Unexpected memory hit during warmup for with_memory={mode}.")
        print(
            f"Warmup with_memory={mode}: {len(warmup['research_tools'])} tools, "
            f"{warmup['score']}/3 facts, {warmup['seconds']:.2f} s.",
            flush=True,
        )

    arms: dict[str, list[dict]] = {"with_memory": [], "without_memory": []}
    for pair in range(args.pairs):
        order = (True, False) if pair % 2 == 0 else (False, True)
        for mode in order:
            name = "with_memory" if mode else "without_memory"
            result = run(api, keys["BOB_KEY"], args.model, mode)
            arms[name].append(result)
            print(
                f"Pair {pair + 1}, {name}: {result['seconds']:.2f} s, "
                f"{len(result['research_tools'])} tools, {result['score']}/3 facts.",
                flush=True,
            )

    report = {
        "incident": INCIDENT,
        "model": args.model,
        "pairs": args.pairs,
        "summary": {name: medians(rows) for name, rows in arms.items()},
        "median_paired_seconds_saved": round(
            statistics.median(
                without["seconds"] - with_["seconds"]
                for with_, without in zip(arms["with_memory"], arms["without_memory"], strict=True)
            ),
            3,
        ),
        "runs": arms,
    }
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))


if __name__ == "__main__":
    main()
