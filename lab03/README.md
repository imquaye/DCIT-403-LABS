# Lab 3: Percepts and Actions as Tools: Function Calling and MCP

**Topic:** Function calling and the Model Context Protocol (MCP)

**Style:** Standalone, code

Instructions are in the DCIT 403 Laboratory Manual (version 2), Lab 3.

## Deliverables

- `server.py` with at least four tools, `client_agent.py`, `concept_check.md`
- `evidence/tool_calls.jsonl` and a screenshot of the MCP Inspector
- `evidence/react_via_mcp.txt` (Wednesday)

Put outputs, traces, logs and screenshots in `evidence/`. Answer `concept_check.md` before the Wednesday session. Steps marked Independent in the manual are done on your own between the Thursday and Wednesday labs.

## Data

`data/pharmacy_stock.csv` is regenerated relative to today by `python scripts/refresh_dates.py` (run from the repository root), so "items expiring within 60 days" always returns results.

**Note on MCP versions.** The manual's code uses `from mcp.server.fastmcp import FastMCP` (mcp 1.x). `requirements.txt` keeps `mcp` below version 2, where this was renamed. If you see `No module named 'mcp.server.fastmcp'`, run `pip install "mcp>=1.9,<2"`.

## Phase 1

From the repository root, run the offline tests with the declared Python dependencies
available. The tests mock LiteLLM and use disposable inventory copies.

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -B -m unittest discover -s lab03 -v
```

The native function-calling demo uses LiteLLM and loads `LLM_MODEL` from the
environment or the repository's `.env`. The command below makes live provider
calls when run with configured credentials. It exposes only the read-only
`check_stock` function.

```sh
python lab03/native_function_call.py "How much Amoxicillin 500mg is in stock?"
```

Start the FastMCP server over stdio with `python lab03/server.py`. With no
override, it reads the repository inventory and rejects sales.

| Tool | Behavior |
| --- | --- |
| `check_stock(item, strength="")` | Looks up an exact item name and optional strength. If multiple rows match, returns the available strengths. |
| `search_items(query)` | Finds rows by a case-insensitive substring in the item name, strength, or form. |
| `list_expiring(days)` | Lists rows by expiry date, from today through the specified number of days, inclusive. |
| `record_sale(item, strength, qty)` | Deducts stock from a unique matching row in a disposable CSV. |

For a sale demonstration, create a fresh disposable copy and launch the server
with its absolute path.

```sh
stock_demo_dir="$(mktemp -d)"
cp lab03/data/pharmacy_stock.csv "$stock_demo_dir/stock.csv"
LAB03_STOCK_CSV="$stock_demo_dir/stock.csv" python lab03/server.py
```

Relative `LAB03_STOCK_CSV` paths resolve from `lab03/`. Use a private temporary
directory and keep the override pointed at the same copy for the full session.
The server rejects the original inventory and the Lab 9 orders file as sale
targets. Sales require a unique item and strength and a positive integer
quantity within available stock. On Linux and Windows, a sidecar lock serializes updates by
server instances using the same path, and atomic replacement keeps the CSV
readable throughout. Keep the lock file in place while the server is running.

## Phase 2

Run the full offline suite from the repository root before making live calls.
The Phase 2 integration test starts the actual stdio server against a temporary
copy and mocks all model responses.

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -B -m unittest discover -s lab03 -v
```

Set `LLM_MODEL` and the provider credential in the repository's `.env` or in
your environment. For Groq, use the configured `groq/...` model and
`GROQ_API_KEY`. The client starts the server and discovers its MCP tool schemas.
To ask a read-only question using the live provider, run:

```sh
python -B lab03/client_agent.py "How many packs of Amoxicillin 500mg are in stock?"
```

For an explicit test sale, use the command form shown below. The client
requires the flag and only permits one sale call whose item, strength, and
quantity match the request.

```sh
python -B lab03/client_agent.py --enable-demo-sales "Sell 2 packs of Amoxicillin 500mg."
```

Run all six live questions in order with:

```sh
python -B lab03/client_agent.py --demo --enable-demo-sales
```

The demo checks stock, searches for Paracetamol, lists expiries within 60 days,
totals the cost of two Paracetamol 500mg packs, sells two Amoxicillin 500mg
packs, and tries to sell 1,000 packs. It uses one private disposable copy in
the system temporary directory for the full run and passes it to the server as `LAB03_STOCK_CSV`.
The client deletes its temporary copy when it exits. The read-only command
uses the repository inventory.

The CLI prints a run ID, provider answers, and a pass, fail, or skipped outcome
for each demo case. To preserve the provider answers, append the CLI output with
`tee -a lab03/evidence/phase2_demo.txt` and enable shell `pipefail` to retain the
client exit status. Each actual MCP invocation appends a UTC-stamped record
with the same run ID and a question ID to `lab03/evidence/tool_calls.jsonl`.
A rejected oversale passes when MCP reports insufficient stock consistent with
the preceding sale. A provider failure stops the demo and preserves prior
lines. Each question is limited to six model requests and eight requested tool
calls.

Capture the MCP Inspector screenshot in `evidence/`, complete
`concept_check.md`, and collect `evidence/react_via_mcp.txt` during the
Wednesday ReAct-via-MCP demonstration.

## Phase 3

The Wednesday runner ports Lab 2's three-field text parser, one-action loop,
`Observation:` stop sequence, duplicate-action check, and `finish` action.
The prompt lists the read-only tools, descriptions, and input schemas
discovered through MCP `list_tools()`. For a tool action, the runner parses
`Action Input` as a JSON object and validates it against the discovered
schema. For `finish`, the input stays plain text.

Valid actions are dispatched through `ClientSession.call_tool`. The runner
feeds the resulting JSON back to the model as an observation. Unknown actions,
bad arguments, and duplicate calls produce adapter feedback. The trace labels
adapter feedback and MCP observations by source. The model receives a text
prompt and stop sequence without native tool definitions.

From the repository root, run the full offline suite, then run one live
question using the configured `LLM_MODEL` and Groq credential:

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -B -m unittest discover -s lab03 -v
python -B lab03/react_via_mcp.py --trace lab03/evidence/react_via_mcp-new.txt
```

In PowerShell, set `$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"` before running
`python -B -m unittest discover -s lab03 -v`. Keep credentials out of version control.

The default question asks for both strengths of Amoxicillin. The runner uses
the repository inventory in read-only mode and gives the model up to six
steps. After a successful MCP observation, the next decision can retry once
if the provider rejects the text format. The adapter waits for both strengths
before requesting a plain-language answer using the verified results.
Each trace is created exclusively. Without `--trace`, the output path is
`evidence/react_via_mcp.txt`. It exits with a nonzero status if it cannot
complete the demonstration. To keep an existing trace intact, give a new path
for an instructor or student rerun:

```sh
python -B lab03/react_via_mcp.py --trace lab03/evidence/react_via_mcp-review.txt
```

### MCP Inspector screenshot

1. From the repository root, launch the Inspector with the stdio pharmacy
   server. The empty stock override selects the read-only repository inventory.

   ```sh
   LAB03_STOCK_CSV= npx @modelcontextprotocol/inspector python -B lab03/server.py
   ```

2. Open the Inspector URL printed in your terminal. Use the **STDIO**
   transport and connect. If you need to enter the target manually, use
   `python` as the command and `-B lab03/server.py` as the arguments.
3. Open **Tools**, list the tools, and select `check_stock`. Enter
   `Amoxicillin` for `item` and `500mg` for `strength`, then run it.
4. Capture the tool list and successful result in
   `lab03/evidence/mcp_inspector.png`. Keep the Inspector token and any
   environment values outside the screenshot.

See the [official MCP Inspector documentation](https://modelcontextprotocol.io/docs/tools/inspector).

Review and rewrite the draft answers in `concept_check.md` before submission.
