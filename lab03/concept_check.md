# Lab 3: Percepts and Actions as Tools: Function Calling and MCP: Concept Check

*AI-assisted draft for personal review. Rewrite the answers in your own words before submission.*

## Q1. List one advantage and one disadvantage of native function calling compared with the Lab 2 text protocol.

One advantage is that the client gets the function name and its arguments in separate fields. For example, it can read `500mg` from the `strength` argument without searching for an `Action Input` line. One disadvantage is that the model and provider must support function calling. The Lab 2 protocol works with a model that can follow a text format.

## Q2. In MCP, what is the difference between a tool and a resource? Give a pharmacy example of each.

A tool lets the client ask the server to do something. For example, `check_stock` looks up how many packs of Amoxicillin 500mg are available. A resource is data the client can read at a specific URI. The pharmacy could publish a copy of its stock list as a resource. In this lab, the server only exposes tools.

## Q3. Why should `record_sale` check the quantity even though the system prompt already says "never oversell"?

The model can make a mistake, and another client can call `record_sale` without seeing the prompt. The server therefore checks that the quantity is a positive whole number and that enough stock is available. In the demo, a sale of two packs reduced the stock from 40 to 38. When the next request was for 1,000 packs, the server rejected it and left the balance at 38.

## Q4. Which messages in the worked example are percepts?

The percepts are the messages the agent receives. These include the user's question and the tool's reply reporting 40 packs of Amoxicillin 500mg. An error message such as `insufficient_stock` also counts as a percept. Calling the tool and sending the final answer are the agent's actions.
