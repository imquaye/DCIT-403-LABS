"""Offline tests with a disposable inventory and mocked LiteLLM replies."""

import asyncio
import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from litellm.types.utils import ModelResponse
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import native_function_call as native
import server


class StockTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stock = directory / "stock.csv"
        shutil.copyfile(server.DEFAULT_STOCK, self.stock)
        self.enterContext(patch.dict(os.environ, {"LAB03_STOCK_CSV": str(self.stock)}))

    def test_unique_lookup(self):
        result = server.check_stock("  AMOXICILLIN ", " 500mg ")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["stock"]["strength"], "500mg")
        self.assertIsInstance(result["stock"]["quantity"], int)

    def test_ambiguous_lookup(self):
        result = server.check_stock("Amoxicillin")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({r["strength"] for r in result["matches"]}, {"250mg", "500mg"})

    def test_missing_lookup(self):
        self.assertEqual(server.check_stock("Unknown item")["status"], "not_found")

    def test_search_matches_form_and_strength(self):
        for query in ("CAPSULES", "500MG"):
            with self.subTest(query=query):
                self.assertTrue(server.search_items(query)["matches"])
        self.assertEqual(server.search_items("no matching text")["matches"], [])
        self.assertEqual(server.search_items(" ")["status"], "invalid_query")

    def test_expiration_inclusive_and_excludes_expired(self):
        today = date.today()
        with self.stock.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(server.FIELDS)
            for days in (-1, 0, 5, 6):
                expiry = today + timedelta(days=days)
                writer.writerow([str(days), "5mg", "tablets", 1, "2.50", expiry.isoformat()])
        self.assertEqual([row["item"] for row in server.list_expiring(5)["matches"]], ["0", "5"])
        self.assertEqual(server.list_expiring(-1)["status"], "invalid_days")

    def test_successful_sale_updates_only_selected_row(self):
        before = server._read_stock(self.stock)
        result = server.record_sale("amoxicillin", "500mg", 2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sold"], 2)
        selected = next(row for row in before if row["item"] == "Amoxicillin" and row["strength"] == "500mg")
        selected["quantity"] = str(int(selected["quantity"]) - 2)
        self.assertEqual(server._read_stock(self.stock), before)

    def test_invalid_quantities_preserve_csv(self):
        before = self.stock.read_bytes()
        for qty in (0, -2, 1.5, "2", True):
            with self.subTest(qty=qty):
                self.assertEqual(server.record_sale("Amoxicillin", "500mg", qty)["status"], "invalid_quantity")
                self.assertEqual(self.stock.read_bytes(), before)

    def test_oversale_preserves_csv(self):
        before = self.stock.read_bytes()
        available = server.check_stock("Amoxicillin", "500mg")["stock"]["quantity"]
        result = server.record_sale("Amoxicillin", "500mg", available + 1)
        self.assertEqual((result["status"], result["available"]), ("insufficient_stock", available))
        self.assertEqual(self.stock.read_bytes(), before)

    def test_missing_item_preserves_csv(self):
        before = self.stock.read_bytes()
        self.assertEqual(server.record_sale("Unknown item", "500mg", 1)["status"], "not_found")
        self.assertEqual(self.stock.read_bytes(), before)

    def test_missing_strength_and_ambiguous_sale_preserve_csv(self):
        with self.stock.open("a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["Amoxicillin", "500mg", "other form", 10, "20.00", "2030-10-10"])
        before = self.stock.read_bytes()
        self.assertEqual(server.record_sale("Amoxicillin", "", 1)["status"], "invalid_strength")
        self.assertEqual(server.record_sale("Amoxicillin", "500mg", 1)["status"], "ambiguous")
        self.assertEqual(self.stock.read_bytes(), before)

    def test_concurrent_sales_do_not_oversell(self):
        available = server.check_stock("Amoxicillin", "500mg")["stock"]["quantity"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(server.record_sale, "Amoxicillin", "500mg", available) for _ in range(2)]
            statuses = [future.result()["status"] for future in futures]
        self.assertCountEqual(statuses, ["ok", "insufficient_stock"])
        self.assertEqual(server.check_stock("Amoxicillin", "500mg")["stock"]["quantity"], 0)

    def test_mcp_tool_registration(self):
        tools = asyncio.run(server.mcp.list_tools())
        self.assertCountEqual(
            [tool.name for tool in tools], ["check_stock", "search_items", "list_expiring", "record_sale"],
        )
        sale = next(tool for tool in tools if tool.name == "record_sale")
        self.assertEqual(sale.inputSchema["properties"]["qty"]["type"], "integer")



class StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_uses_original_inventory_read_only(self):
        before = server.DEFAULT_STOCK.read_bytes()
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(server.LAB / "server.py")],
            env={"LAB03_STOCK_CSV": ""},
        )
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                args = {"item": "Amoxicillin", "strength": "500mg"}
                lookup = await session.call_tool("check_stock", args)
                sale = await session.call_tool("record_sale", {**args, "qty": 1})
                self.assertFalse(lookup.isError)
                self.assertFalse(sale.isError)
                self.assertEqual(json.loads(lookup.content[0].text)["status"], "ok")
                self.assertEqual(json.loads(sale.content[0].text)["status"], "read_only")
        self.assertEqual(server.DEFAULT_STOCK.read_bytes(), before)


def response(message):
    return ModelResponse(choices=[{"index": 0, "message": {"role": "assistant", **message}}])


def tool_call(name, arguments):
    return {"id": "stock-1", "type": "function", "function": {"name": name, "arguments": arguments}}


class NativeTests(unittest.TestCase):
    @patch.object(native, "check_stock", return_value={"status": "ok", "stock": {"quantity": 40}})
    @patch.object(native, "completion")
    def test_native_tool_round_trip(self, complete, lookup):
        call = tool_call("check_stock", '{"item":"Amoxicillin","strength":"500mg"}')
        complete.side_effect = [response({"tool_calls": [call]}), response({"content": "There are 40."})]
        self.assertEqual(native.run("mock-model", "How much is in stock?"), "There are 40.")
        lookup.assert_called_once_with("Amoxicillin", "500mg")
        first, second = [entry.kwargs for entry in complete.call_args_list]
        self.assertEqual(first["tools"], [native.CHECK_STOCK_TOOL])
        self.assertEqual(first["tool_choice"]["function"]["name"], "check_stock")
        self.assertEqual(second["messages"][-2]["tool_calls"], [call])
        tool_message = second["messages"][-1]
        self.assertEqual((tool_message["role"], tool_message["tool_call_id"]), ("tool", "stock-1"))
        self.assertEqual(json.loads(tool_message["content"])["stock"]["quantity"], 40)

    @patch.object(native, "check_stock")
    @patch.object(native, "completion")
    def test_invalid_calls_are_returned_without_dispatch(self, complete, lookup):
        for name, args, status in (
            ("record_sale", "{}", "unknown_tool"),
            ("check_stock", "{", "invalid_arguments"),
            ("check_stock", "[]", "invalid_arguments"),
            ("check_stock", '{"item":1}', "invalid_arguments"),
            ("check_stock", '{"item":"x","qty":1}', "invalid_arguments"),
        ):
            with self.subTest(name=name, args=args):
                complete.reset_mock()
                complete.side_effect = [
                    response({"tool_calls": [tool_call(name, args)]}),
                    response({"content": "Lookup unavailable."}),
                ]
                native.run("mock-model", "What is in stock?")
                tool_message = complete.call_args.kwargs["messages"][-1]
                self.assertEqual(json.loads(tool_message["content"])["status"], status)
        lookup.assert_not_called()

    @patch.object(native, "completion", return_value=Mock(
        choices=[Mock(message=Mock(tool_calls=None))],
    ))
    def test_missing_tool_call_stops(self, complete):
        with self.assertRaisesRegex(ValueError, "did not return a stock tool call"):
            native.run("mock-model", "What is in stock?")
        complete.assert_called_once()


if __name__ == "__main__":
    unittest.main()
