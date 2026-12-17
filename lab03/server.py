"""Expose the Lab 3 pharmacy inventory over MCP stdio."""

import csv
import os
import tempfile
from datetime import date
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from mcp.server.fastmcp import FastMCP
from pydantic import StrictInt

LAB = Path(__file__).resolve().parent
DEFAULT_STOCK = LAB / "data" / "pharmacy_stock.csv"
PROTECTED = (DEFAULT_STOCK, LAB.parent / "lab09" / "data" / "orders.csv")
FIELDS = ("item", "strength", "form", "quantity", "unit_price_ghs", "expiry_date")
mcp = FastMCP("Lab 3 pharmacy stock")


def _stock_path():
    override = os.environ.get("LAB03_STOCK_CSV", "").strip()
    path = Path(override).expanduser() if override else DEFAULT_STOCK
    return (LAB / path).resolve()


def _read_stock(path):
    with path.open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("Unexpected pharmacy inventory columns.")
        return list(reader)


def _summary(row):
    return {**row, "quantity": int(row["quantity"])}


def _normalize(value):
    return value.strip().casefold()


def _matching(rows, item, strength):
    item, strength = _normalize(item), _normalize(strength)
    return [
        row for row in rows
        if _normalize(row["item"]) == item
        and (not strength or _normalize(row["strength"]) == strength)
    ]


def _match_result(matches):
    if not matches:
        return {"status": "not_found", "message": "No matching inventory item."}
    if len(matches) != 1:
        return {
            "status": "ambiguous",
            "message": "The item and strength must identify exactly one inventory row.",
            "matches": [_summary(row) for row in matches],
        }
    return {"status": "ok", "stock": _summary(matches[0])}


@mcp.tool()
def check_stock(item: str, strength: str = "") -> dict:
    """Look up an exact item name and optional strength, ignoring case and outer whitespace."""
    return _match_result(_matching(_read_stock(_stock_path()), item, strength))


@mcp.tool()
def search_items(query: str) -> dict:
    """Find inventory rows containing a nonempty query in the item name, strength, or form."""
    query = _normalize(query)
    if not query:
        return {"status": "invalid_query", "message": "Enter a nonempty search query."}
    rows = _read_stock(_stock_path())
    matches = [row for row in rows if any(query in _normalize(row[k]) for k in FIELDS[:3])]
    return {"status": "ok", "matches": [_summary(row) for row in matches]}


@mcp.tool()
def list_expiring(days: StrictInt) -> dict:
    """List stock expiring from today through the given number of days, inclusive."""
    if type(days) is not int or days < 0:
        return {"status": "invalid_days", "message": "Days must be a nonnegative integer."}
    today = date.today()
    rows = _read_stock(_stock_path())
    matches = [
        row for row in rows
        if 0 <= (date.fromisoformat(row["expiry_date"]) - today).days <= days
    ]
    return {"status": "ok", "matches": [_summary(row) for row in sorted(
        matches, key=lambda row: row["expiry_date"]
    )]}


def _protected(path):
    return any(path == original.resolve() or (
        original.exists() and path.exists() and path.samefile(original)
    ) for original in PROTECTED)


def _replace_stock(path, rows):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", newline="", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            writer = csv.DictWriter(file, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink()


@mcp.tool()
def record_sale(item: str, strength: str, qty: StrictInt) -> dict:
    """Deduct a positive integer quantity from one exact item and strength on a disposable CSV."""
    if type(qty) is not int or qty <= 0:
        return {"status": "invalid_quantity", "message": "Quantity must be a positive integer."}
    if not _normalize(strength):
        return {"status": "invalid_strength", "message": "A strength is required for a sale."}

    path = _stock_path()
    if _protected(path):
        return {"status": "read_only", "message": "Set LAB03_STOCK_CSV to a disposable inventory copy."}
    if not path.is_file():
        return {"status": "missing_inventory", "message": "The disposable inventory CSV must already exist."}

    # Closing the sidecar releases the lock even when the inventory is replaced.
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        rows = _read_stock(path)
        matches = _matching(rows, item, strength)
        result = _match_result(matches)
        if result["status"] != "ok":
            return result
        row = matches[0]
        available = int(row["quantity"])
        if qty > available:
            return {"status": "insufficient_stock", "available": available, "requested": qty}
        row["quantity"] = str(available - qty)
        _replace_stock(path, rows)
        return {"status": "ok", "sold": qty, "stock": _summary(row)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
