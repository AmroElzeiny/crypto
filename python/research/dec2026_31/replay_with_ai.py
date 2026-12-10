"""Re-run the December sample with a causal, offline-execution AI veto."""
import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from bybit_spot import backtest
from bybit_spot.backtesting.report import generate_report
from bybit_spot.io import atomic_write_json

script_root = Path(__file__).resolve().parent
root = script_root.parent / os.environ.get("PO3_AI_REPLAY_DATA", script_root.name)
model = os.environ.get("PO3_AI_REPLAY_MODEL", "opencode/deepseek-v4.1-flash-free")
cache = root / ("decisions_" + model.replace("/", "_").replace(":", "_") + ".json")
decisions = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
used_decisions = {}
original_replay = backtest.replay


def ask_openrouter(features):
    key = next(line.partition("=")[2].strip().strip('"\x27')
               for line in (root.parents[1] / ".env").read_text(encoding="utf-8-sig").splitlines()
               if line.partition("=")[0].strip() == "OPENROUTER_API_KEY")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": (
            "Assess this anonymized historical PO3 long setup before entry. Use only the supplied "
            "price structure and relative volume evidence. Return JSON with decision APPROVE or REJECT "
            "and a short reason. " + json.dumps(features, allow_nan=False)
        )}],
        "response_format": {"type": "json_object"},
        "reasoning": {"effort": "none"},
        "max_tokens": 4096,
        "provider": {"allow_fallbacks": False, "max_price": {"prompt": 0, "completion": 0, "request": 0}},
    }
    request = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
                                     json.dumps(payload).encode(),
                                     {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                result = json.load(response)
            reply = result["choices"][0]["message"].get("content") or ""
            answer = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
            decision = str(answer.get("decision", "")).strip().upper()
            if decision not in {"APPROVE", "REJECT"} or not isinstance(answer.get("reason"), str):
                raise ValueError("Invalid OpenRouter decision")
            return {**answer, "decision": decision, "model": result["model"], "session": result["id"]}
        except (ValueError, KeyError, IndexError, TypeError):
            if attempt == 2:
                raise
        except urllib.error.HTTPError as error:
            if error.code not in {429, 502, 503, 504} or attempt == 2:
                print(f"OpenRouter HTTP {error.code}: {error.read().decode()[:450]}", flush=True)
                raise
            time.sleep(10 * (attempt + 1))


def ask_model(features):
    if model.startswith("nvidia/") and model.endswith(":free"):
        return ask_openrouter(features)
    with tempfile.TemporaryDirectory() as folder:
        launcher = shutil.which("opencode.cmd")
        executable = (Path(launcher).parent / "node_modules/opencode-ai/bin/opencode.exe") if launcher else Path("opencode")
        command = [
            str(executable), "run", "--model", model, "--format", "json", "--",
            "Review the attached anonymized historical PO3 long setup as a strict pre-trade veto. "
            "Use only these decision-time features and evidence. Consider price structure and relative volume "
            "together. APPROVE only if the evidence supports entry. Otherwise REJECT. "
            "Return one JSON object with decision (APPROVE or REJECT) and a short reason. No tools. "
            + json.dumps(features, allow_nan=False),
        ]
        result = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                timeout=180, env={**os.environ, "OPENCODE_PERMISSION": '{"*":"deny"}'})
        result.check_returncode()
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    reply = "".join(event["part"]["text"] for event in events if event["type"] == "text")
    answer = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
    if answer.get("decision") not in {"APPROVE", "REJECT"} or not isinstance(answer.get("reason"), str):
        raise ValueError(f"Invalid model decision: {reply}")
    return {**answer, "model": model, "session": events[0]["sessionID"]}


def gated_replay(market, symbol, opportunities, *args):
    def approve(candidate, observed):
        assert not observed["hard_rejection"]
        assert all(stage["last_start"] is None or
                   stage["last_start"] + market.period <= candidate.time
                   for stage in observed["stages"].values())
        key = f"{candidate.key}@{candidate.time}"
        closed = [bar for bar in market.timeframe_bars[max(0, candidate.bar_index - 8):candidate.bar_index + 1]
                  if bar is not None and int(bar.time) + market.period <= candidate.time]
        reference = closed[-1].close
        features = {
            "direction": "long", "timeframe_minutes": 15, "price_score": candidate.score,
            "stop_distance_percent_of_last_close": 100 * (reference - candidate.stop) / reference,
            "target_reward_to_risk": args[2].target_rr,
            "recent_candle_shape_percent": [
                {"body": 100 * (bar.close - bar.open) / reference,
                 "range": 100 * (bar.high - bar.low) / reference,
                 "close_relative_to_last_close": 100 * (bar.close / reference - 1)}
                for bar in closed
            ],
            "stages": {stage: {field: value for field, value in data.items()
                               if field not in {"event_volume", "baseline_volume", "start", "last_start"}}
                       for stage, data in observed["stages"].items()},
            "reaction_to_sweep_rvol": observed["reaction_to_sweep_rvol"],
        }
        decision = decisions.get(key)
        if decision is None:
            decision = {"symbol": symbol, "decision_epoch": candidate.time,
                        **ask_model(features), "features": features}
            decisions[key] = decision
            atomic_write_json(cache, decisions)
            print(f"{len(decisions)} | {symbol} | AI {decision['decision']}", flush=True)
        elif decision["features"] != features:
            raise ValueError(f"Cached features differ for {key}")
        used_decisions[key] = decision
        return decision["decision"] == "APPROVE"

    original_replay(market, symbol, opportunities, *args, ai_gate=approve)


backtest.replay = gated_replay
output = root / os.environ.get("PO3_AI_REPLAY_OUTPUT", "study_ai")
record = backtest.run_experiments(argparse.Namespace(
    history=root / "history", output=output, period="M15", variants=["combined_hard"],
    train_days=0, test_days=0, fee_bps=10, slippage_bps=5, deposit=10_000,
    parameters=None, grid=None, allow_partial=False,
))
if len(record["runs"]) != 31 or not used_decisions or any(run["status"] != "completed" for run in record["runs"]):
    raise RuntimeError("The replay did not cover all symbols and expected eligible setups")
record["model"] = f"Python PO3/FVG Bybit Spot replay with research AI veto using {model}"
record["ai_decisions"] = used_decisions
atomic_write_json(output / "ai_decisions.json", used_decisions)
atomic_write_json(output / "runs.json", record)
generate_report(output / "runs.json", output / "performance.pdf")
