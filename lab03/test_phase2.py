"""Offline tests for the native model loop and actual MCP stdio transport."""

import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from litellm.types.utils import ModelResponse
from mcp.types import CallToolResult, TextContent, Tool

import client_agent as agent


def model_reply(*calls, content=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": f"call-{index}", "type": "function",
             "function": {"name": name, "arguments": arguments}}
            for index, (name, arguments) in enumerate(calls)
        ]
    return ModelResponse(choices=[{"index": 0, "message": message}])


def tool(name, properties):
    return Tool(
        name=name, description=f"Test {name}",
        inputSchema={"type": "object", "properties": properties, "required": list(properties)},
    )


LOOKUP = tool("lookup", {"item": {"type": "string"}})
SALE = tool("record_sale", {
    "item": {"type": "string"}, "strength": {"type": "string"}, "qty": {"type": "integer"},
})
SALE_QUESTION = "Sell 2 packs of Amoxicillin 500mg."
SALE_ARGS = '{"item":"Amoxicillin","strength":"500mg","qty":2}'


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_record = agent.QuestionRun("run-1", "question-1", directory / "evidence.jsonl")
        self.session = AsyncMock()
        self.session.list_tools.side_effect = [
            SimpleNamespace(tools=[LOOKUP], nextCursor="next"),
            SimpleNamespace(tools=[SALE], nextCursor=None),
        ]
        self.session.call_tool.return_value = CallToolResult(
            content=[], structuredContent={"status": "ok", "stock": {"quantity": 38}},
        )
        self.schemas = await agent.discover_tools(self.session)
        self.model = self.enterContext(patch.object(agent, "acompletion", new_callable=AsyncMock))

    async def answer(self, question="How much is in stock?", enabled=False):
        return await agent.answer_question(self.session, self.schemas, "mock", question, self.run_record, enabled)

    async def test_dynamic_discovery_and_round_trip(self):
        self.assertEqual(self.session.list_tools.await_args_list[1].kwargs, {"cursor": "next"})
        self.model.side_effect = [
            model_reply(("lookup", '{"item":"test"}')), model_reply(content="38"),
        ]
        self.assertEqual(await self.answer(), "38")
        tools = self.model.await_args_list[0].kwargs["tools"]
        self.assertEqual([entry["function"]["name"] for entry in tools], ["lookup"])
        self.assertEqual(tools[0]["function"]["parameters"], LOOKUP.inputSchema)
        self.session.call_tool.assert_awaited_once_with("lookup", {"item": "test"})
        message = self.model.await_args.kwargs["messages"][-1]
        self.assertEqual(message["tool_call_id"], "call-0")
        self.assertEqual(json.loads(message["content"])["stock"]["quantity"], 38)

    async def test_malformed_and_unauthorized_calls_never_reach_mcp(self):
        self.model.side_effect = [
            model_reply(
                ("unknown", "{}"), ("lookup", "{"), ("lookup", "[]"),
                ("lookup", '{"item":3}'), ("lookup", '{"item":"a","item":"b"}'),
                ("record_sale", SALE_ARGS),
            ),
            model_reply(content="No stock data."),
        ]
        with self.assertRaisesRegex(agent.AgentError, "without an MCP invocation"):
            await self.answer(enabled=True)
        self.session.call_tool.assert_not_awaited()
        self.assertFalse(self.run_record.evidence.exists())
        messages = self.model.await_args.kwargs["messages"]
        self.assertEqual(
            [json.loads(message["content"])["status"] for message in messages if message["role"] == "tool"],
            ["unknown_tool", *(["invalid_arguments"] * 4), "sale_denied"],
        )

    async def test_sales_require_flag_and_exact_request_and_run_once(self):
        self.assertIsNone(agent.authorized_sale(SALE_QUESTION, False))
        self.assertIsNone(agent.authorized_sale("Can you sell 2 packs of Amoxicillin 500mg?", True))
        self.assertEqual(agent.authorized_sale("Sell 1 pack of ORS 20.5g.", True)["strength"], "20.5g")
        self.model.side_effect = [
            model_reply(("record_sale", SALE_ARGS.replace(":2", ":3")),
                        ("record_sale", SALE_ARGS), ("record_sale", SALE_ARGS)),
            model_reply(content="Sold two packs."),
        ]
        await self.answer(SALE_QUESTION, True)
        choice = self.model.await_args_list[0].kwargs["tool_choice"]
        self.assertEqual(choice["function"]["name"], "record_sale")
        self.session.call_tool.assert_awaited_once_with("record_sale", json.loads(SALE_ARGS))
        self.assertEqual(len(self.run_record.evidence.read_text().splitlines()), 1)

    async def test_mcp_errors_are_logged_and_reported(self):
        self.session.call_tool.side_effect = [
            RuntimeError("private payload"), CallToolResult(content=[], isError=True),
            CallToolResult(content=[TextContent(type="text", text="invalid data")]),
        ]
        self.model.side_effect = [
            model_reply(*[("lookup", '{"item":"test"}')] * 3), model_reply(content="Failed."),
        ]
        with self.assertRaisesRegex(agent.AgentError, "MCP tool failed"):
            await self.answer()
        entries = [json.loads(line) for line in self.run_record.evidence.read_text().splitlines()]
        self.assertEqual(
            [entry["result_summary"]["status"] for entry in entries],
            ["mcp_error", "mcp_error", "invalid_mcp_result"],
        )
        self.assertNotIn("private payload", self.run_record.evidence.read_text())

    async def test_throttle_keeps_prior_evidence_and_redacts_credentials(self):
        error = RuntimeError("private provider error")
        error.status_code = 429
        self.run_record.evidence.write_text('{"prior":true}\n')
        self.model.side_effect = [model_reply(("lookup", '{"item":"mock-secret-value"}')), error]
        with patch.dict(os.environ, {"GROQ_API_KEY": "mock-secret-value"}):
            with self.assertRaisesRegex(agent.AgentError, "429"):
                await self.answer()
        prior, entry = map(json.loads, self.run_record.evidence.read_text().splitlines())
        self.assertTrue(prior["prior"])
        self.assertEqual(entry["run_id"], "run-1")
        self.assertEqual(entry["question_id"], "question-1")
        self.assertTrue(entry["timestamp"].endswith("+00:00"))
        self.assertGreaterEqual(entry["duration_ms"], 0)
        self.assertEqual(entry["arguments"], {"item": "[redacted]"})

    async def test_tool_call_and_iteration_limits(self):
        self.model.return_value = model_reply(*[("lookup", "{}")] * (agent.MAX_CALLS + 1))
        with self.assertRaisesRegex(agent.AgentError, "Tool-call limit"):
            await self.answer()
        self.model.reset_mock()
        self.model.return_value = model_reply(("lookup", "{}"))
        with self.assertRaisesRegex(agent.AgentError, "iteration limit"):
            await self.answer()
        self.assertEqual(self.model.await_count, agent.MAX_ROUNDS)
        self.session.call_tool.assert_not_awaited()

    async def test_demo_reports_partial_provider_failure(self):
        output = io.StringIO()
        self.model.side_effect = [model_reply(content="Unsupported answer.")]
        with redirect_stdout(output):
            passed = await agent.run_demo(self.session, self.schemas, "mock", "demo", self.run_record.evidence)
        self.assertFalse(passed)
        self.assertIn("stock: failed", output.getvalue())
        self.assertIn("oversale: not run", output.getvalue())
        self.assertFalse(self.run_record.evidence.exists())


class StdioDemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_six_mocked_questions_with_one_real_inventory_session(self):
        original = agent.LAB / "data" / "pharmacy_stock.csv"
        before = original.read_bytes()
        related = agent.LAB.parent / "lab09" / "data" / "orders.csv"
        orders = related.read_bytes()
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            stock = Path(directory) / "stock.csv"
            evidence = Path(directory) / "calls.jsonl"
            shutil.copyfile(original, stock)
            with stock.open(newline="", encoding="utf-8") as file:
                expiry = ", ".join(
                    row["item"] for row in csv.DictReader(file)
                    if 0 <= (date.fromisoformat(row["expiry_date"]) - date.today()).days <= 60
                ) or "No items expire within 60 days."
            replies = [
                model_reply(("check_stock", '{"item":"Amoxicillin","strength":"500mg"}')),
                model_reply(content="40 packs."),
                model_reply(("search_items", '{"query":"Paracetamol"}')),
                model_reply(content="Two Paracetamol strengths."),
                model_reply(("list_expiring", '{"days":60}')),
                model_reply(content=expiry),
                model_reply(("check_stock", '{"item":"Paracetamol","strength":"500mg"}')),
                model_reply(content="GHS 16.00."),
                model_reply(("record_sale", SALE_ARGS)), model_reply(content="Sold two packs."),
                model_reply(("record_sale", SALE_ARGS.replace(":2", ":1000"))),
                model_reply(content="Sale rejected because only 38 remain."),
            ]
            async with agent.pharmacy_session(stock) as session:
                schemas = await agent.discover_tools(session)
                self.assertEqual(set(schemas), {"check_stock", "search_items", "list_expiring", "record_sale"})
                output = io.StringIO()
                with patch.object(agent, "acompletion", side_effect=replies), redirect_stdout(output):
                    self.assertTrue(await agent.run_demo(session, schemas, "mock", "integration", evidence))
            entries = [json.loads(line) for line in evidence.read_text().splitlines()]
            self.assertEqual([entry["question_id"] for entry in entries], [case for case, _ in agent.DEMO])
            self.assertEqual(entries[-2]["result_summary"]["stock_quantity"], 38)
            self.assertEqual(entries[-1]["result_summary"]["available"], 38)
            self.assertEqual(entries[-1]["result_summary"]["status"], "insufficient_stock")
            self.assertNotEqual(stock.read_bytes(), before)
            self.assertEqual(output.getvalue().count("passed (1 MCP calls)"), 6)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(related.read_bytes(), orders)


if __name__ == "__main__":
    unittest.main()
