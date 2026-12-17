"""Run the Lab 2 text ReAct protocol with read-only pharmacy tools over MCP."""

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from client_agent import (
    LAB, acompletion, decode_arguments, discover_tools, load_dotenv,
    pharmacy_session, redact_arguments, result_payload,
)
import litellm
from jsonschema import validate
from jsonschema.exceptions import ValidationError

TRACE = LAB / "evidence" / "react_via_mcp.txt"
QUESTION = "How many packs of Amoxicillin are in stock at each strength, 500mg and 250mg?"
MAX_STEPS = 6
STOP = ["Observation:"]
GENERATION_FAILURE = "HTTP 400 generation_parse_failure"

# Port of Lab 2's parser. Importing that script would load its local tools and .env.
ACTION_RE = re.compile(
    r"Thought:[ \t]*(?P<thought>.+?)[ \t]*\n"
    r"[ \t]*Action:[ \t]*(?P<action>\w+)[ \t]*\n"
    r"[ \t]*Action Input:[ \t]*(?P<input>.*)",
    re.DOTALL,
)
REPLY_FIELD_RE = re.compile(r"^[ \t]*(?:Thought|Action|Action Input|Observation):", re.MULTILINE)


def parse(text):
    text = text.replace("\r\n", "\n").strip()
    match = ACTION_RE.fullmatch(text)
    if match and len(REPLY_FIELD_RE.findall(text)) == 3:
        action_input = match["input"].strip()
        if match["thought"].strip() and action_input:
            return match["action"], action_input
    return None, None


def provider_error(error):
    """Read provider details privately and return only fixed categories and a parsed error object."""
    status = getattr(error, "status_code", None)
    if status == 429:
        return "HTTP 429 rate limit", {}
    if status != 400:
        return f"HTTP {status}" if type(status) is int else "transport_error", {}

    body = None
    response = getattr(error, "response", None)
    if response is not None:
        try:
            body = response.json()
        except ValueError:
            pass
    if not isinstance(body, dict) or "error" not in body:
        body = getattr(error, "body", None)
    if not isinstance(body, dict):
        # Some LiteLLM versions retain the Groq JSON only in the exception message.
        message = str(error)
        start = re.search(r'\{\s*"error"\s*:', message)
        if start:
            try:
                body, _ = json.JSONDecoder().raw_decode(message[start.start():])
            except ValueError:
                pass
    details = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(details, dict):
        details = {}
    code = details.get("code")
    if code == "tool_use_failed":
        return "HTTP 400 tool_use_failed", details
    message = details.get("message")
    if (
        isinstance(message, str)
        and (details.get("param") == "stop" or re.search(r"[\x22\x27]stop[\x22\x27]|\bstop parameter\b", message))
        and re.search(r"not supported|unsupported|does not support|not allowed|unknown parameter", message, re.I)
    ):
        return "HTTP 400 unsupported_parameter (stop)", {}
    if (
        details.get("type") == "invalid_request_error"
        and details.get("param") is None
        and "failed_generation" in details
        and isinstance(message, str)
        and all(re.search(rf"\b{word}\b", message, re.I) for word in ("failed", "model", "generated"))
    ):
        return GENERATION_FAILURE, details
    return "HTTP 400 invalid_request" if details.get("type") == "invalid_request_error" else "HTTP 400 bad_request", {}


def log_provider_error(log, category, details):
    log(f"Provider error: {category}.")
    if category == GENERATION_FAILURE:
        code = details.get("code")
        # Only recognizable generation-error identifiers may leave the classifier.
        if isinstance(code, str) and re.fullmatch(
            r"(?:model_)?(?:generation|parsing|parse)_(?:failed|error)", code,
        ):
            safe_code = code
        else:
            safe_code = "unreported" if code is None else "unrecognized"
        log(f"Provider details: code={safe_code}, type=invalid_request_error, param=unreported.")


def normalize_failed_generation(details):
    generation = details.get("failed_generation")
    try:
        call = decode_arguments(generation) if isinstance(generation, str) else generation
        if not isinstance(call, dict) or set(call) != {"name", "arguments"}:
            return None
        name, arguments = call["name"], call["arguments"]
        if isinstance(arguments, str):
            arguments = decode_arguments(arguments)
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return None
        if name == "assistant":
            if set(arguments) != {"Thought", "Action", "Action Input"}:
                return None
            thought, name, arguments = (arguments[key] for key in ("Thought", "Action", "Action Input"))
            if not isinstance(thought, str) or not thought.strip() or not isinstance(name, str):
                return None
            if isinstance(arguments, str) and name != "finish":
                arguments = decode_arguments(arguments)
        if name == "finish" and isinstance(arguments, str):
            value = arguments
        elif isinstance(arguments, dict):
            value = json.dumps(arguments, allow_nan=False)
        else:
            return None
        reply = f"Thought: Recover a structured action rejected by the provider.\nAction: {name}\nAction Input: {value}"
        return reply if parse(reply)[0] is not None else None
    except (TypeError, ValueError):
        return None


async def ask(model, messages, options):
    response = await acompletion(
        model=model, messages=messages, temperature=0, timeout=30, num_retries=0, **options,
    )
    return response.choices[0].message.content or ""


async def ask_final_answer(model, question, observation):
    """Ask the model for a plain-language answer using only verified MCP data."""
    messages = [
        {"role": "system", "content": (
            "Answer the user's inventory question in plain language. "
            "Use only the verified MCP inventory result supplied below. "
            "Do not call tools and do not emit Thought, Action, or Action Input markers."
        )},
        {"role": "user", "content": (
            f"Original question: {question}\n"
            f"Verified MCP result: {json.dumps(observation, ensure_ascii=False, allow_nan=False)}"
        )},
    ]
    response = await acompletion(
        model=model, messages=messages, temperature=0, timeout=30, num_retries=0,
    )
    answer = (response.choices[0].message.content or "").strip()
    if REPLY_FIELD_RE.search(answer):
        action, value = parse(answer)
        return value if action == "finish" else ""
    return answer


def build_prompt(tools):
    catalog = "\n".join(
        f"- {name}: {tool['description']} Input schema: {json.dumps(tool['parameters'])}"
        for name, tool in tools.items()
    )
    return f"""You answer read-only pharmacy inventory questions using a text protocol.
Available MCP actions:
{catalog}
- finish: return the final answer in plain text.

Write exactly one action per reply. Use these three fields:
Thought: <brief description of the next action>
Action: <available action name or finish>
Action Input: <one JSON object for an MCP action, or plain text for finish>

For check_stock, pass item and strength separately, for example
{{"item":"Amoxicillin","strength":"500mg"}}. If asked about two strengths,
look up each strength in its own action before giving the final answer.
Wait for the host to supply an observation. Never write an observation or
use native function calling. Do not repeat an identical tool call. Base
inventory answers on the observed results. If a call fails, correct the
action or report the failure without guessing."""


async def observe(session, action, raw_input, tools, seen):
    if action not in tools:
        return "Adapter", {"status": "unknown_action", "available": [*tools, "finish"]}
    schema = tools[action]["parameters"]
    try:
        arguments = decode_arguments(raw_input)
        if not isinstance(arguments, dict) or arguments.keys() - schema.get("properties", {}).keys():
            raise ValueError("Unexpected arguments.")
        validate(arguments, schema)
    except (TypeError, ValueError, ValidationError):
        return "Adapter", {"status": "invalid_arguments", "message": "Use a JSON object matching the schema."}

    key = (action, json.dumps(arguments, sort_keys=True))
    if key in seen:
        return "Adapter", {"status": "duplicate_action", "message": "Use the previous observation."}
    seen.add(key)
    try:
        async with asyncio.timeout(20):
            result = await session.call_tool(action, arguments)
        return "MCP", result_payload(result)
    except Exception:
        return "MCP", {"status": "mcp_error", "message": "The tool invocation failed or timed out."}


async def run_agent(session, model, question, log):
    discovered = await discover_tools(session)
    tools = {
        name: entry["function"] for name, entry in discovered.items()
        if name not in {"record_sale", "finish"}
    }
    log("Discovered ReAct actions: " + ", ".join(tools))
    messages = [
        {"role": "system", "content": build_prompt(tools)},
        {"role": "user", "content": question},
    ]
    seen = set()
    verified_observations = []
    requested_strengths = set(re.findall(r"\d+(?:\.\d+)?mg", question, re.I))
    requested_strengths = {strength.lower() for strength in requested_strengths}
    options = {"stop": STOP}
    correction_used = False
    for step in range(1, MAX_STEPS + 1):
        log(f"--- Step {step} ---")
        try:
            reply = await ask(model, messages, options)
        except Exception as error:
            category, details = provider_error(error)
            log_provider_error(log, category, details)
            if category in {
                "HTTP 400 tool_use_failed", "HTTP 400 unsupported_parameter (stop)", GENERATION_FAILURE,
            } and not correction_used:
                correction_used = True
                if category == "HTTP 400 unsupported_parameter (stop)":
                    options.pop("stop")
                elif category == GENERATION_FAILURE:
                    messages.append({"role": "user", "content": (
                        "Answer in the normal text channel. Output exactly three lines. Begin "
                        "with Thought: Check inventory. On the next line write Action: followed "
                        "by one action name. On the third line write Action Input: followed by "
                        "one inline JSON object. Stop there and wait for the inventory result."
                    )})
                else:
                    messages.append({"role": "user", "content": (
                        "Write your next reply as plain text with exactly these fields: "
                        "Thought:, Action:, Action Input:. Do not make a native function call."
                    )})
                log("Retrying once with the corrected text request.")
                try:
                    reply = await ask(model, messages, options)
                except Exception as retry_error:
                    category, details = provider_error(retry_error)
                    log_provider_error(log, category, details)
                    reply = normalize_failed_generation(details) if category == "HTTP 400 tool_use_failed" else None
                    if reply is None:
                        log("Stopped: provider request failed.")
                        return None
                    log("Recovered a structured action from the provider error.")
            else:
                log("Stopped: provider request failed.")
                return None

        action, action_input = parse(reply)
        if action is None:
            source = "Adapter"
            result = {"status": "invalid_reply", "message": "Use Thought, Action, and Action Input in order."}
            log("Model reply was empty or did not match the ReAct format.")
        else:
            messages.append({"role": "assistant", "content": reply})
            log(f"Action: {action}\nAction Input: {action_input}")
            if action == "finish":
                source = "Adapter"
                result = {"status": "missing_observation", "message": "Look up all requested strengths before finishing."}
            else:
                source, result = await observe(session, action, action_input, tools, seen)
                if source == "MCP" and result["status"] == "ok":
                    # A new observation starts a new decision with its own retry.
                    correction_used = False
                    verified_observations.append(result)

        payload = json.dumps(result, ensure_ascii=False)
        log(f"Observation: [{source}] {payload}")
        messages.append({"role": "user", "content": f"Observation: {payload}"})

        if verified_observations:
            observed_strengths = {
                value["stock"].get("strength", "").lower()
                for value in verified_observations
                if isinstance(value.get("stock"), dict)
                and value["stock"].get("item", "").casefold() in question.casefold()
            }
            if not requested_strengths or requested_strengths.issubset(observed_strengths):
                log("Verified MCP observation. Requesting one clean final answer from the model.")
                try:
                    final_answer = await ask_final_answer(model, question, verified_observations)
                except Exception as final_error:
                    category, details = provider_error(final_error)
                    log_provider_error(log, category, details)
                    log("Stopped: clean final-answer request failed.")
                    return None
                final_answer = final_answer.strip()
                if not final_answer:
                    log("Stopped: model returned no final answer.")
                    return None
                log(f"Final answer: {final_answer}")
                return final_answer
            missing = ", ".join(sorted(requested_strengths - observed_strengths))
            messages[-1]["content"] += f"\nStill needed: {missing}. Use one check_stock action."

    log(f"Stopped: reached the {MAX_STEPS}-step limit without a grounded final answer.")
    return None


async def run_demo(model, question, trace):
    # Exclusive creation protects earlier runs and the other lab evidence.
    with trace.open("x", encoding="utf-8") as file:
        def log(line):
            safe_line = redact_arguments({"line": line})["line"]
            file.write(safe_line + "\n")
            file.flush()
            print(safe_line, flush=True)

        log(f"UTC start: {datetime.now(timezone.utc).isoformat()}")
        log(f"Model: {model}")
        log(f"Question: {question}")
        try:
            async with pharmacy_session() as session:
                return await run_agent(session, model, question, log)
        except Exception as error:
            log(f"Stopped: MCP session or trace failed ({type(error).__name__}).")
            return None


def main():
    # Provider replies may contain Unicode spaces unavailable in Windows pipes.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?", default=QUESTION)
    parser.add_argument("--trace", type=Path, default=TRACE, help="Path for a new trace file.")
    args = parser.parse_args()
    load_dotenv(LAB.parent / ".env")
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        parser.exit(1, "Set LLM_MODEL in the environment or repository .env.\n")
    litellm.suppress_debug_info = True
    try:
        answer = asyncio.run(run_demo(model, args.question, args.trace))
    except FileExistsError:
        parser.exit(1, "Trace already exists. Choose a new path with --trace.\n")
    except OSError:
        parser.exit(1, "Could not create the trace file.\n")
    return 0 if answer is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
