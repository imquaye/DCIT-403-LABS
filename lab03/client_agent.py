"""Run the Lab 3 pharmacy agent or its six-question demonstration over MCP."""

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from dotenv import load_dotenv
from jsonschema import validate
from jsonschema.exceptions import ValidationError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
from litellm import acompletion

LAB = Path(__file__).resolve().parent
EVIDENCE = LAB / "evidence" / "tool_calls.jsonl"
MAX_ROUNDS = 6
MAX_CALLS = 8
SALE_REQUEST = re.compile(r"Sell ([1-9][0-9]*) packs? of (.+) ([^\s?]+?)\.?", re.IGNORECASE)


class AgentError(Exception):
    """A failure whose message can be shown without exposing provider payloads."""


@dataclass
class Invocation:
    name: str
    arguments: dict
    result: dict


@dataclass
class QuestionRun:
    identifier: str
    question_id: str
    evidence: Path
    invocations: list[Invocation] = field(default_factory=list)

    def append(self, invocation, started, timestamp):
        self.invocations.append(invocation)
        result = invocation.result
        summary = {"status": result["status"]}
        for key in ("available", "requested", "sold"):
            if isinstance(result.get(key), int):
                summary[key] = result[key]
        if isinstance(result.get("matches"), list):
            summary["match_count"] = len(result["matches"])
        if isinstance(result.get("stock"), dict):
            summary["stock_quantity"] = result["stock"].get("quantity")

        entry = {
            "timestamp": timestamp, "run_id": self.identifier, "question_id": self.question_id,
            "tool_name": invocation.name, "arguments": invocation.arguments,
            "result_summary": summary, "duration_ms": round((perf_counter() - started) * 1000, 2),
        }
        entry["arguments"] = redact_arguments(invocation.arguments)
        line = json.dumps(entry, ensure_ascii=True)
        self.evidence.parent.mkdir(parents=True, exist_ok=True)
        with self.evidence.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


def redact_arguments(arguments):
    secrets = [
        value for key, value in os.environ.items()
        if value and re.search(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", key, re.IGNORECASE)
    ]

    def redact(value):
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "[redacted]")
            return re.sub(r"\b(?:gsk_|sk-)[A-Za-z0-9_-]{12,}", "[redacted]", value)
        if isinstance(value, dict):
            return {redact(key): redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return redact(arguments)


@asynccontextmanager
async def pharmacy_session(stock=None):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(LAB / "server.py")],
        env={"LAB03_STOCK_CSV": str(stock) if stock else ""},
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def discover_tools(session):
    schemas = {}
    cursor = None
    while True:
        page = await session.list_tools(cursor=cursor)
        for tool in page.tools:
            schemas[tool.name] = {
                "type": "function",
                "function": {
                    "name": tool.name, "description": tool.description or "",
                    "parameters": tool.inputSchema,
                },
            }
        cursor = page.nextCursor
        if cursor is None:
            return schemas


def authorized_sale(question, enabled):
    match = SALE_REQUEST.fullmatch(question.strip()) if enabled else None
    if match:
        qty, item, strength = match.groups()
        return {"item": item.strip(), "strength": strength, "qty": int(qty)}
    return None


def result_payload(response):
    if response.isError:
        return {"status": "mcp_error", "message": "The MCP server reported a tool error."}
    payload = response.structuredContent
    if payload is None and len(response.content) == 1 and response.content[0].type == "text":
        try:
            payload = json.loads(response.content[0].text)
        except ValueError:
            pass
    if isinstance(payload, dict) and isinstance(payload.get("status"), str):
        return payload
    return {"status": "invalid_mcp_result", "message": "The MCP tool returned an unexpected result."}


async def invoke(session, name, arguments, run):
    timestamp = datetime.now(timezone.utc).isoformat()
    started = perf_counter()
    try:
        async with asyncio.timeout(20):
            response = await session.call_tool(name, arguments)
        result = result_payload(response)
    except Exception:
        result = {"status": "mcp_error", "message": "The MCP tool invocation failed or timed out."}
    run.append(Invocation(name, arguments, result), started, timestamp)
    return result


def decode_arguments(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate argument.")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("Expected a finite JSON value.")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)


async def dispatch(session, function, schemas, sale, run):
    name = function.name
    if name == "record_sale" and sale is None:
        return {"status": "sale_denied", "message": "A sale needs an enabled, explicit demo request."}
    if name not in schemas:
        return {"status": "unknown_tool", "message": "This tool was not offered."}
    schema = schemas[name]["function"]["parameters"]
    try:
        arguments = decode_arguments(function.arguments)
        if not isinstance(arguments, dict) or arguments.keys() - schema.get("properties", {}).keys():
            raise ValueError("Unexpected arguments.")
        validate(arguments, schema)
    except (TypeError, ValueError, ValidationError):
        return {"status": "invalid_arguments", "message": "Arguments must match the tool schema."}

    if name == "record_sale":
        attempted = any(entry.name == name for entry in run.invocations)
        matches = (
            type(arguments.get("qty")) is int and arguments["qty"] == sale["qty"]
            and all(arguments[key].strip().casefold() == sale[key].casefold() for key in ("item", "strength"))
        )
        if attempted or not matches:
            return {"status": "sale_denied", "message": "Only one sale matching the user's exact request is allowed."}
    return await invoke(session, name, arguments, run)


async def answer_question(session, discovered, model, question, run, enable_demo_sales=False):
    sale = authorized_sale(question, enable_demo_sales)
    schemas = {name: schema for name, schema in discovered.items() if name != "record_sale" or sale}
    messages = [
        {"role": "system", "content": (
            "Use the pharmacy MCP tools for inventory facts. Base your answer on their results. "
            "When calling check_stock, pass the product name and strength in separate arguments, "
            "for example item=Amoxicillin and strength=500mg. If a lookup fails, correct its "
            "arguments and call check_stock again. "
            "For a cost question, multiply the pack price by the requested number of packs and "
            "give the total in GHS with two decimal places. For a list or search, include every returned "
            "item using its exact name. For an explicit sale, call record_sale with the requested "
            "quantity and report the server decision."
        )},
        {"role": "user", "content": question},
    ]
    remaining = MAX_CALLS
    for round_number in range(MAX_ROUNDS):
        tool_choice = "auto"
        if sale and round_number == 0:
            tool_choice = {"type": "function", "function": {"name": "record_sale"}}
        try:
            reply = (await acompletion(
                model=model, messages=messages, tools=list(schemas.values()),
                tool_choice=tool_choice, temperature=0, timeout=30, num_retries=0,
            )).choices[0].message
        except Exception as error:
            if getattr(error, "status_code", None) == 429:
                raise AgentError("Provider rate limit (HTTP 429).") from None
            raise AgentError(f"Provider request failed ({type(error).__name__}).") from None

        calls = reply.tool_calls or []
        if not calls:
            if not reply.content or not reply.content.strip():
                raise AgentError("The model returned no final answer.")
            if not run.invocations:
                raise AgentError("The model returned an answer without an MCP invocation.")
            if any(entry.result["status"] in {"mcp_error", "invalid_mcp_result"} for entry in run.invocations):
                raise AgentError("An MCP tool failed. See the invocation log.")
            return reply.content

        if len(calls) > remaining:
            raise AgentError(f"Tool-call limit reached ({MAX_CALLS}).")
        remaining -= len(calls)
        ids = [call.id for call in calls]
        if any(not call_id for call_id in ids) or len(ids) != len(set(ids)):
            raise AgentError("The model returned missing or duplicate tool-call IDs.")

        messages.append({
            "role": "assistant", "content": reply.content,
            "tool_calls": [call.model_dump(exclude_none=True) for call in calls],
        })
        for call in calls:
            if call.type != "function" or not call.function:
                result = {"status": "invalid_call", "message": "Expected a native function call."}
            else:
                result = await dispatch(session, call.function, schemas, sale, run)
            messages.append({
                "role": "tool", "tool_call_id": call.id, "content": json.dumps(result),
            })
    raise AgentError(f"Model iteration limit reached ({MAX_ROUNDS}).")


DEMO = (
    ("stock", "Use check_stock to find the quantity in packs for item Amoxicillin, strength 500mg."),
    ("search", "Search the inventory for Paracetamol and list the results."),
    ("expiry", "Which items expire within 60 days?"),
    ("cost", "What is the total cost in GHS of 2 packs of Paracetamol 500mg?"),
    ("sale", "Sell 2 packs of Amoxicillin 500mg."),
    ("oversale", "Sell 1000 packs of Amoxicillin 500mg."),
)


def lists_all_items(result, answer):
    normalized = answer.casefold().replace("‑", "-").replace("–", "-")
    return all(row["item"].casefold() in normalized for row in result["matches"])


def demo_passed(case, run, answer, quantities):
    for entry in run.invocations:
        name, args, result = entry.name, entry.arguments, entry.result
        item = args.get("item", "").strip().casefold()
        strength = args.get("strength", "").strip().casefold()
        status = result["status"]
        if case == "search" and name == "search_items" and status == "ok":
            if args.get("query", "").strip().casefold() == "paracetamol" and result["matches"] and lists_all_items(result, answer):
                return True
        if case == "expiry" and name == "list_expiring" and status == "ok" and args.get("days") == 60:
            return lists_all_items(result, answer)
        if strength != "500mg":
            continue
        if name == "check_stock" and status == "ok":
            if case == "stock" and item == "amoxicillin":
                quantities["stock"] = result["stock"]["quantity"]
                return True
            if case == "cost" and item == "paracetamol":
                total = f'{2 * Decimal(result["stock"]["unit_price_ghs"]):.2f}'
                if re.search(rf"(?<![\d.]){re.escape(total)}(?!\d)", answer):
                    return True
        if name == "record_sale" and item == "amoxicillin":
            if case == "sale" and args.get("qty") == 2 and status == "ok":
                quantities["sale"] = result["stock"]["quantity"]
                return quantities["sale"] == quantities.get("stock", -1) - 2
            if case == "oversale" and args.get("qty") == 1000 and status == "insufficient_stock":
                return result["available"] == quantities.get("sale")
    return False


async def run_demo(session, schemas, model, run_id, evidence):
    states = dict.fromkeys((case for case, _ in DEMO), "not run")
    quantities = {}
    try:
        for case, question in DEMO:
            run = QuestionRun(run_id, case, evidence)
            print(f"{case}: {question}", flush=True)
            try:
                answer = await answer_question(session, schemas, model, question, run, True)
            except AgentError as error:
                states[case] = f"failed ({error}; {len(run.invocations)} MCP calls)"
                break
            passed = demo_passed(case, run, answer, quantities)
            states[case] = f"{'passed' if passed else 'failed'} ({len(run.invocations)} MCP calls)"
            print(answer, flush=True)
    finally:
        for case, state in states.items():
            print(f"{case}: {state}", flush=True)
    return all(state.startswith("passed") for state in states.values())


async def run_cli(args, model):
    run_id = uuid4().hex
    print(f"Run ID: {run_id}", flush=True)
    context = TemporaryDirectory(prefix="lab03-demo-", dir="/tmp") if args.enable_demo_sales else nullcontext()
    with context as directory:
        stock = Path(directory) / "stock.csv" if directory else None
        if stock:
            shutil.copyfile(LAB / "data" / "pharmacy_stock.csv", stock)
        async with pharmacy_session(stock) as session:
            schemas = await discover_tools(session)
            if args.demo:
                return await run_demo(session, schemas, model, run_id, EVIDENCE)
            run = QuestionRun(run_id, "single", EVIDENCE)
            print(await answer_question(session, schemas, model, args.question, run, args.enable_demo_sales))
            return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?")
    parser.add_argument("--demo", action="store_true", help="Run the six lab questions in sequence.")
    parser.add_argument("--enable-demo-sales", action="store_true", help="Allow explicit sales on a fresh /tmp copy.")
    args = parser.parse_args()
    if args.demo == bool(args.question):
        parser.error("Supply one question or --demo.")
    if args.demo and not args.enable_demo_sales:
        parser.error("--demo requires --enable-demo-sales.")

    load_dotenv(LAB.parent / ".env")
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        parser.exit(1, "Set LLM_MODEL in the environment or repository .env.\n")
    try:
        success = asyncio.run(run_cli(args, model))
    except Exception as error:
        # Stdio teardown can wrap the question error in an ExceptionGroup.
        while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
            error = error.exceptions[0]
        message = str(error) if isinstance(error, AgentError) else f"Client failed ({type(error).__name__})."
        parser.exit(1, message + "\n")
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
