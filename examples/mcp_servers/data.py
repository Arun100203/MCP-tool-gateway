"""Sample upstream MCP server: analytics warehouse, including long-running tools (exports, backfills)."""

from __future__ import annotations

import sys
from typing import Annotated, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

server = MCPServer("data", instructions="Analytics warehouse: SQL, metrics, dashboards, exports and backfills.")
RO = ToolAnnotations(read_only_hint=True)


@server.tool(annotations=RO)
def list_tables(schema: Annotated[str, Field(description="Warehouse schema, e.g. 'analytics'")] = "analytics") -> dict:
    """List tables in a warehouse schema with row counts and last update time."""
    return {"tables": [{"name": n, "rows": r} for n, r in
                       [("orders", 1_204_332), ("payments", 2_993_120), ("customers", 88_210), ("refunds", 40_022)]]}


@server.tool(annotations=RO)
def describe_table(table: Annotated[str, Field(description="Fully qualified table, e.g. 'analytics.orders'")]) -> dict:
    """Show a table's columns, types, descriptions and partitioning."""
    return {"table": table, "columns": [{"name": "id", "type": "bigint"}, {"name": "amount", "type": "numeric"},
                                        {"name": "created_at", "type": "timestamp"}], "partitioned_by": "created_at"}


@server.tool(annotations=RO)
def run_sql_query(sql: Annotated[str, Field(description="Read-only SQL (SELECT only)")],
                  limit: Annotated[int, Field(ge=1, le=10000, description="Max rows returned")] = 100) -> dict:
    """Run a read-only SQL query against the analytics warehouse and return rows."""
    rows = [{"day": f"2026-12-{d:02d}", "orders": 1000 + d * 7, "revenue": round(25000.5 + d * 311.2, 2)}
            for d in range(1, min(limit, 400) + 1)]
    return {"columns": ["day", "orders", "revenue"], "rows": rows, "row_count": len(rows)}


@server.tool(annotations=RO)
def get_metric(name: Annotated[str, Field(description="Metric name, e.g. 'daily_active_users'")],
               start: str, end: str, granularity: Literal["hour", "day", "week"] = "day") -> dict:
    """Get a business metric time series (KPIs like revenue, DAU, churn)."""
    return {"metric": name, "points": [{"t": start, "v": 1520}, {"t": end, "v": 1611}]}


@server.tool(annotations=RO)
def forecast_metric(name: str, horizon_days: Annotated[int, Field(ge=1, le=365)] = 30) -> dict:
    """Forecast a business metric for the next N days with confidence intervals."""
    return {"metric": name, "horizon_days": horizon_days, "forecast": [{"day": 1, "v": 1650, "lo": 1500, "hi": 1800}]}


@server.tool(annotations=RO)
def list_dashboards(owner: str | None = None) -> dict:
    """List analytics dashboards with owners and view counts."""
    return {"dashboards": [{"id": "db1", "title": "Revenue", "owner": owner or "finance"}]}


@server.tool()
def create_dashboard(title: str, charts: Annotated[list[str], Field(description="SQL or metric names per chart")]
                     ) -> dict:
    """Create a dashboard from a list of charts."""
    return {"id": "db9", "title": title, "charts": len(charts)}


@server.tool(annotations=RO)
async def data_quality_check(table: str, checks: list[Literal["nulls", "duplicates", "freshness", "schema"]],
                             ctx: Context | None = None) -> dict:
    """Run data quality checks (nulls, duplicates, freshness, schema drift) on a table."""
    await anyio.sleep(0.2)
    return {"table": table, "results": {c: "pass" for c in checks}}


@server.tool(annotations=RO)
async def export_report(query: Annotated[str, Field(description="SQL for the report")],
                        format: Literal["csv", "parquet", "xlsx"] = "csv",
                        duration_s: Annotated[float, Field(description="Demo only: simulated runtime")] = 4.0,
                        ctx: Context | None = None) -> dict:
    """Export a large query result to a file (CSV/Parquet/Excel) in storage. Long-running: minutes for big tables."""
    steps = 4
    for i in range(steps):
        await anyio.sleep(duration_s / steps)
        if ctx:
            await ctx.report_progress(i + 1, steps, f"exported {(i + 1) * 25}%")
    return {"file": f"s3://exports/report.{format}", "rows": 1_204_332, "size_mb": 182.4}


@server.tool()
async def run_backfill(table: str, start_date: str, end_date: str,
                       duration_s: Annotated[float, Field(description="Demo only: simulated runtime")] = 5.0,
                       ctx: Context | None = None) -> dict:
    """Recompute a table's data for a date range (backfill). Long-running: can take 30+ minutes in production."""
    await anyio.sleep(duration_s)
    return {"table": table, "partitions_rewritten": 31, "status": "complete"}


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--http":
        server.run("streamable-http", host="127.0.0.1", port=int(sys.argv[2]))
    else:
        server.run()
