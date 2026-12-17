"""Offline ReAct tests with mocked provider replies and real MCP stdio."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from litellm import BadRequestError

import react_via_mcp as react


def reply(action, arguments):
    return f"Thought: Identify the next step.\nAction: {action}\nAction Input: {arguments}"


def response(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def bad_request(**details):
    error = BadRequestError(
        message="Sensitive diagnostics excluded from the trace.",
        model="openai/gpt-oss-20b", llm_provider="groq",
        response=httpx.Response(400, json={"error": details},
                                request=httpx.Request("POST", "https://example.invalid")),
    )
    return error


class ReActTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_mcp_recovers_from_bad_actions(self):
        original = react.LAB / "data" / "pharmacy_stock.csv"
        before = original.read_bytes()
        logs = []
        replies = [
            reply("invented_tool", "{}"),
            reply("record_sale", '{"item":"Amoxicillin","strength":"500mg","qty":2}'),
            reply("check_stock", '{"item":1}'),
            reply("check_stock", '{"item":"Amoxicillin","strength":"500mg"}'),
            "40 packs.",
        ]
        with patch.object(react, "acompletion", new_callable=AsyncMock,
                          side_effect=map(response, replies)) as model:
            async with react.pharmacy_session() as session:
                self.assertEqual(await react.run_agent(session, "mock", "Stock?", logs.append), "40 packs.")

        trace = "\n".join(logs)
        self.assertEqual(trace.count('"status": "unknown_action"'), 2)
        self.assertIn('"status": "invalid_arguments"', trace)
        self.assertEqual(trace.count("Observation: [MCP]"), 1)
        self.assertIn('"quantity": 40', trace)
        self.assertIn("Final answer: 40 packs.", trace)
        self.assertEqual(original.read_bytes(), before)
        for call in model.await_args_list[:-1]:
            self.assertEqual(call.kwargs["stop"], ["Observation:"])
            self.assertNotIn("tools", call.kwargs)
        prompt = model.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("- search_items:", prompt)
        self.assertIn("- list_expiring:", prompt)
        self.assertIn('"properties"', prompt)
        self.assertNotIn("record_sale", prompt)

    async def test_provider_failure_retains_observation_and_protects_trace(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.txt"
            failure = RuntimeError("private provider payload")
            failure.status_code = 429
            replies = [response(reply("check_stock", '{"item":"Amoxicillin","strength":"250mg"}')), failure]
            with patch.object(react, "acompletion", new_callable=AsyncMock,
                              side_effect=replies) as model, redirect_stdout(io.StringIO()):
                self.assertIsNone(await react.run_demo("mock", "Stock?", trace))
                saved = trace.read_text()
                with self.assertRaises(FileExistsError):
                    await react.run_demo("mock", "Stock?", trace)
            self.assertEqual(model.await_count, 2)
            self.assertIn("Observation: [MCP]", saved)
            self.assertIn("HTTP 429 rate limit", saved)
            self.assertNotIn("private provider payload", saved)
            self.assertNotIn("Final answer:", saved)
            self.assertEqual(trace.read_text(), saved)

    async def test_malformed_json_never_reaches_mcp(self):
        session = AsyncMock()
        tools = {"lookup": {"parameters": {"type": "object"}}}
        for raw in ("{", "[]", '{"x":1,"x":2}', '{"x":NaN}'):
            with self.subTest(raw=raw):
                source, result = await react.observe(session, "lookup", raw, tools, set())
                self.assertEqual((source, result["status"]), ("Adapter", "invalid_arguments"))
        session.call_tool.assert_not_awaited()

    async def test_rejected_native_action_recovers_through_real_mcp(self):
        inventory = react.LAB / "data" / "pharmacy_stock.csv"
        before = inventory.read_bytes()
        generation = json.dumps({
            "name": "assistant",
            "arguments": {"Thought": "Check stock.", "Action": "check_stock",
                          "Action Input": {"item": "Amoxicillin", "strength": "500mg"}},
        })
        rejected = bad_request(code="tool_use_failed", failed_generation=generation)
        replies = [rejected, rejected, response(reply("finish", "40 packs."))]
        logs = []
        with patch.object(react, "acompletion", new_callable=AsyncMock, side_effect=replies) as model:
            async with react.pharmacy_session() as session:
                self.assertEqual(await react.run_agent(session, "mock", "Stock?", logs.append), "40 packs.")
        trace = "\n".join(logs)
        self.assertEqual(model.await_count, 3)
        self.assertEqual(trace.count("Retrying once"), 1)
        self.assertIn("HTTP 400 tool_use_failed", trace)
        self.assertIn("Observation: [MCP]", trace)
        self.assertNotIn("Sensitive diagnostics", trace)
        self.assertEqual(inventory.read_bytes(), before)

    async def test_recovery_cannot_bypass_validation_or_retry_again(self):
        first_error = bad_request(code="tool_use_failed")
        for name, args, feedback in (
            ("record_sale", {"item": "Amoxicillin", "strength": "500mg", "qty": 2}, "unknown_action"),
            ("check_stock", {"item": 123}, "invalid_arguments"),
            ("made_up", {}, "unknown_action"),
        ):
            with self.subTest(name=name, args=args):
                rejected = bad_request(code="tool_use_failed", failed_generation={"name": name, "arguments": args})
                logs = []
                with patch.object(react, "acompletion", new_callable=AsyncMock,
                                  side_effect=[first_error, rejected, first_error]) as model:
                    async with react.pharmacy_session() as session:
                        with patch.object(session, "call_tool", new_callable=AsyncMock) as call_tool:
                            self.assertIsNone(await react.run_agent(session, "mock", "Stock?", logs.append))
                            call_tool.assert_not_awaited()
                self.assertEqual(model.await_count, 3)
                self.assertEqual(sum("Retrying once" in line for line in logs), 1)
                self.assertTrue(any(feedback in line for line in logs))

    async def test_only_explicit_unsupported_stop_removes_stop_and_retries(self):
        unsupported = bad_request(message="The 'stop' parameter is not supported.", type="invalid_request_error")
        other = bad_request(message="Bad model name.", type="invalid_request_error")
        async with react.pharmacy_session() as session:
            with patch.object(react, "acompletion", new_callable=AsyncMock, side_effect=[unsupported, other]) as model:
                logs = []
                self.assertIsNone(await react.run_agent(session, "mock", "Stock?", logs.append))
            self.assertEqual(model.await_count, 2)
            self.assertIn("stop", model.await_args_list[0].kwargs)
            self.assertNotIn("stop", model.await_args_list[1].kwargs)
            with patch.object(react, "acompletion", new_callable=AsyncMock, side_effect=other) as model:
                self.assertIsNone(await react.run_agent(session, "mock", "Stock?", logs.append))
            model.assert_awaited_once()
        self.assertIn("Provider error: HTTP 400 invalid_request.", logs)
        self.assertNotIn("Bad model name.", logs)

    async def test_generation_parse_failure_retries_with_same_parameters(self):
        rejected = bad_request(
            message="Parsing failed. The model generated output that could not be parsed.",
            type="invalid_request_error", code="model_parse_error",
            failed_generation="private rejected model output",
        )
        replies = [
            rejected,
            response(reply("check_stock", '{"item":"Amoxicillin","strength":"500mg"}')),
            response(reply("finish", "40 packs.")),
        ]
        logs = []
        with patch.object(react, "acompletion", new_callable=AsyncMock, side_effect=replies) as model:
            async with react.pharmacy_session() as session:
                self.assertEqual(await react.run_agent(session, "mock", "Stock?", logs.append), "40 packs.")
        self.assertEqual(model.await_count, 3)
        self.assertTrue(all(call.kwargs["stop"] == react.STOP for call in model.await_args_list[:-1]))
        self.assertNotIn("stop", model.await_args.kwargs)
        trace = "\n".join(logs)
        self.assertIn("HTTP 400 generation_parse_failure", trace)
        self.assertIn("code=model_parse_error, type=invalid_request_error, param=unreported", trace)
        self.assertIn("Observation: [MCP]", trace)
        self.assertNotIn("private rejected model output", trace)

    async def test_two_strengths_allow_recovery_after_progress(self):
        first = response(reply("check_stock", '{"item":"Amoxicillin","strength":"500mg"}'))
        replies = [
            bad_request(message="Parsing failed. The model generated invalid text.",
                        type="invalid_request_error", failed_generation="private"),
            first,
            response(reply("finish", "Only 40 packs.")),
            first,
            bad_request(code="tool_use_failed"),
            response(reply("check_stock", '{"item":"Amoxicillin","strength":"250mg"}')),
            response("500mg: 40 packs. 250mg: 12 packs."),
        ]
        logs = []
        with patch.object(react, "acompletion", new_callable=AsyncMock, side_effect=replies) as model:
            async with react.pharmacy_session() as session:
                answer = await react.run_agent(session, "mock", react.QUESTION, logs.append)
        trace = "\n".join(logs)
        self.assertEqual(answer, "500mg: 40 packs. 250mg: 12 packs.")
        self.assertEqual(trace.count("Observation: [MCP]"), 2)
        self.assertIn('"status": "duplicate_action"', trace)
        self.assertIn('"status": "missing_observation"', trace)
        self.assertEqual(trace.count("Retrying once"), 2)
        verified = model.await_args.kwargs["messages"][1]["content"]
        for quantity in (40, 12):
            self.assertIn(f'"quantity": {quantity}', verified)

    def test_malformed_failed_generation_is_rejected(self):
        for generation in ("{", "[]", {"name": "check_stock", "arguments": "{bad"},
                           {"name": "check_stock\nAction: record_sale", "arguments": {}},
                           {"name": "check_stock", "arguments": {}, "unexpected": True}):
            with self.subTest(generation=generation):
                self.assertIsNone(react.normalize_failed_generation({"failed_generation": generation}))

    def test_parser_keeps_the_lab2_three_field_contract(self):
        text = reply("finish", "First line.\nSecond line.")
        self.assertEqual(react.parse(text.replace("\n", "\r\n")), ("finish", "First line.\nSecond line."))
        for invalid in ("", "Action: finish\nAction Input: yes", text + "\nObservation: invented", text + "\n" + text):
            with self.subTest(invalid=invalid):
                self.assertEqual(react.parse(invalid), (None, None))

    async def test_clean_final_answer_request_uses_verified_mcp_result(self):
        replies = [
            response(reply("check_stock", '{"item":"Amoxicillin","strength":"500mg"}')),
            response("Amoxicillin 500mg is in stock at 40 packs."),
        ]
        logs = []
        with patch.object(react, "acompletion", new_callable=AsyncMock,
                          side_effect=replies) as model:
            async with react.pharmacy_session() as session:
                answer = await react.run_agent(
                    session, "mock",
                    "How many packs of Amoxicillin 500mg are in stock?",
                    logs.append,
                )
        self.assertEqual(answer, "Amoxicillin 500mg is in stock at 40 packs.")
        self.assertEqual(model.await_count, 2)
        action_call, final_call = model.await_args_list
        self.assertEqual(action_call.kwargs["stop"], react.STOP)
        self.assertNotIn("stop", final_call.kwargs)
        self.assertNotIn("tools", final_call.kwargs)
        final_messages = final_call.kwargs["messages"]
        self.assertIn("Verified MCP result", final_messages[1]["content"])
        self.assertIn('"quantity": 40', final_messages[1]["content"])
        self.assertNotIn("Thought:", final_messages[0]["content"])
        self.assertIn("Final answer: Amoxicillin 500mg is in stock at 40 packs.", "\n".join(logs))


if __name__ == "__main__":
    unittest.main()
