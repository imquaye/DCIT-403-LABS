"""Demonstrate a native LiteLLM function call using the read-only stock lookup."""

import argparse
import json
import os

from dotenv import load_dotenv
from litellm import completion

from server import LAB, check_stock

CHECK_STOCK_TOOL = {
    "type": "function",
    "function": {
        "name": "check_stock",
        "description": "Look up stock by exact item name and optional strength.",
        "parameters": {
            "type": "object",
            "properties": {
                "item": {"type": "string", "description": "Name of the pharmacy item."},
                "strength": {"type": "string", "description": "Strength, for example 500mg."},
            },
            "required": ["item"],
            "additionalProperties": False,
        },
    },
}


def dispatch(call):
    """Validate the model's tool name and arguments before calling local code."""
    if call.type != "function" or call.function.name != "check_stock":
        return {"status": "unknown_tool", "message": "Only check_stock is available."}
    try:
        args = json.loads(call.function.arguments)
    except (TypeError, ValueError):
        return {"status": "invalid_arguments", "message": "Expected a JSON object."}
    if (
        not isinstance(args, dict)
        or args.keys() - {"item", "strength"}
        or not isinstance(args.get("item"), str)
        or not args["item"].strip()
        or not isinstance(args.get("strength", ""), str)
    ):
        return {"status": "invalid_arguments", "message": "Provide an item and optional strength as text."}
    return check_stock(args["item"], args.get("strength", ""))


def run(model, question):
    messages = [
        {"role": "system", "content": "Use check_stock for inventory facts. Base your answer on its result."},
        {"role": "user", "content": question},
    ]
    options = {"model": model, "temperature": 0, "timeout": 30, "num_retries": 0}
    reply = completion(
        messages=messages, tools=[CHECK_STOCK_TOOL],
        tool_choice={"type": "function", "function": {"name": "check_stock"}}, **options,
    ).choices[0].message
    calls = reply.tool_calls or []
    if not calls:
        raise ValueError("The model did not return a stock tool call.")

    followup = [*messages, {
        "role": "assistant", "content": reply.content,
        "tool_calls": [call.model_dump(exclude_none=True) for call in calls],
    }]
    for call in calls:
        followup.append({
            "role": "tool",
            "tool_call_id": call.id,
            "content": json.dumps(dispatch(call), ensure_ascii=False),
        })

    final = completion(messages=followup, **options).choices[0].message.content
    if not final or not final.strip():
        raise ValueError("The model returned no final answer.")
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?", default="How much Amoxicillin 500mg is in stock?")
    args = parser.parse_args()
    load_dotenv(LAB.parent / ".env")
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        parser.exit(1, "Set LLM_MODEL in the environment or repository .env.\n")
    try:
        print(run(model, args.question))
    except Exception as error:
        parser.exit(1, f"Function-calling demonstration failed ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
