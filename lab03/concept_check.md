# Lab 3: Percepts and Actions as Tools: Function Calling and MCP: Concept Check

## Personal review status

These draft answers are technically complete, but I must personally review and rewrite them in my own words before submission, as required by the laboratory manual.

## Q1. List one advantage and one disadvantage of native function calling compared with the Lab 2 text protocol.

Native function calling gives the model and client structured tool names and typed or schema-defined arguments, reducing dependence on a custom text parser. Its disadvantages include dependence on provider/model support and possible provider-specific handling of tool calls. The Lab 2 text protocol is provider-agnostic at the transport level, but requires the application to parse text reliably and protect against malformed or duplicate actions.


## Q2. In MCP, what is the difference between a tool and a resource? Give a pharmacy example of each.

A tool is an operation that the client may invoke to perform an action or compute a result, while a resource is data identified and exposed by a URI for clients to read. In this lab, `check_stock` or `record_sale` is a tool. A read-only snapshot of the pharmacy inventory could be represented as a resource, if the server exposes one; this implementation instead exposes inventory operations as tools and no inventory resource.


## Q3. Why should `record_sale` check the quantity even though the system prompt already says "never oversell"?

A model or system prompt is not a reliable security or data-integrity boundary: it can misinterpret a request, produce malformed arguments, or be bypassed by another client. `record_sale` validates that the quantity is a positive integer and that unique item and strength selection has enough stock. It performs validation and decrement under a sidecar lock on the disposable CSV so concurrent sale requests cannot oversell.


## Q4. Which messages in the worked example are percepts?

The user's question is an initial percept. Subsequent percepts are tool-result messages or MCP observations that contain inventory data or errors, as these inputs inform the next agent decision. The assistant's tool request and final answer are actions; the message or protocol feedback telling the agent what happened is a percept.

