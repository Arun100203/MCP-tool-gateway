"""Sample upstream MCP server: chat, email, calendar, documents and tickets. Deterministic fake data."""

from __future__ import annotations

import sys
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

server = MCPServer("workspace", instructions="Team communication, calendar, documents and support tickets.")
RO = ToolAnnotations(read_only_hint=True)
DESTRUCTIVE = ToolAnnotations(destructive_hint=True)


@server.tool()
def slack_send_message(channel: Annotated[str, Field(description="Channel name like '#deploys' or a user id")],
                       text: Annotated[str, Field(description="Message text, Slack markdown allowed")],
                       thread_ts: Annotated[str | None, Field(description="Reply in this thread")] = None) -> dict:
    """Post a message to a Slack channel or direct message, optionally as a thread reply."""
    return {"ok": True, "channel": channel, "ts": "1734600000.000100"}


@server.tool(annotations=RO)
def slack_list_channels(query: Annotated[str | None, Field(description="Filter channels by name")] = None,
                        limit: int = 50) -> dict:
    """List Slack channels the bot can access, with member counts and topics."""
    chans = ["#general", "#deploys", "#incidents", "#payments-team", "#data-eng"]
    return {"channels": [c for c in chans if not query or query in c][:limit]}


@server.tool(annotations=RO)
def slack_search_messages(query: str, channel: str | None = None,
                          after: Annotated[str | None, Field(description="ISO date lower bound")] = None,
                          limit: int = 20) -> dict:
    """Search Slack message history by keywords, channel and date."""
    return {"messages": [{"channel": channel or "#incidents", "user": "carol", "text": f"Seeing errors on {query}"}]}


@server.tool()
def email_send(to: Annotated[list[str], Field(description="Recipient email addresses")], subject: str,
               body: Annotated[str, Field(description="Plain text or HTML body")],
               cc: list[str] | None = None) -> dict:
    """Send an email on behalf of the user."""
    return {"sent": True, "message_id": "<abc123@mail.example.com>", "to": to}


@server.tool(annotations=RO)
def email_search(query: Annotated[str, Field(description="Search terms, supports from: and subject: filters")],
                 limit: int = 10) -> dict:
    """Search the user's mailbox and return matching message summaries."""
    return {"messages": [{"id": "m1", "from": "vendor@example.com", "subject": f"Re: {query}", "snippet": "..."}]}


@server.tool(annotations=RO)
def email_get_thread(thread_id: str) -> dict:
    """Get a full email thread with all messages and attachments metadata."""
    return {"thread_id": thread_id, "messages": [{"from": "a@example.com", "body": "Hello"}]}


@server.tool(annotations=RO)
def calendar_list_events(start: Annotated[str, Field(description="ISO datetime")],
                         end: Annotated[str, Field(description="ISO datetime")],
                         calendar_id: str = "primary") -> dict:
    """List calendar events in a time range."""
    return {"events": [{"id": "e1", "title": "Sprint planning", "start": start, "attendees": 6}]}


@server.tool()
def calendar_create_event(title: str, start: Annotated[str, Field(description="ISO datetime")],
                          duration_min: Annotated[int, Field(ge=5, le=480)] = 30,
                          attendees: Annotated[list[str] | None, Field(description="Attendee emails")] = None,
                          location: str | None = None) -> dict:
    """Create a calendar event (meeting) and invite attendees."""
    return {"id": "e42", "title": title, "start": start, "invited": attendees or []}


@server.tool(annotations=RO)
def calendar_find_free_slots(attendees: list[str], duration_min: int = 30,
                             within_days: Annotated[int, Field(ge=1, le=30)] = 5) -> dict:
    """Find time slots when all attendees are free for a meeting of the given length."""
    return {"slots": ["2026-12-21T10:00:00Z", "2026-12-21T15:30:00Z", "2026-12-22T09:00:00Z"]}


@server.tool(annotations=RO)
def docs_search(query: str, space: Annotated[str | None, Field(description="Wiki space key")] = None,
                limit: int = 10) -> dict:
    """Search the internal wiki and knowledge base documents."""
    return {"documents": [{"id": "d7", "title": f"Runbook: {query}", "space": space or "ENG"}]}


@server.tool(annotations=RO)
def docs_get_document(doc_id: str, format: Literal["markdown", "text"] = "markdown") -> str:
    """Read a wiki or knowledge base document by id."""
    return "# Runbook\n\n" + "\n".join(f"{i}. Step {i}: check the service dashboard" for i in range(1, 60))


@server.tool()
def docs_create_document(title: str, body: Annotated[str, Field(description="Markdown content")],
                         space: str = "ENG", parent_id: str | None = None) -> dict:
    """Create a new wiki page in a space."""
    return {"id": "d99", "title": title, "url": "https://wiki.example.com/d99"}


@server.tool()
def create_ticket(project: Annotated[str, Field(description="Project key, e.g. 'PAY'")], summary: str,
                  description: str = "", type: Literal["bug", "task", "story", "incident"] = "task",
                  priority: Literal["low", "medium", "high", "critical"] = "medium") -> dict:
    """Create a support or project ticket (Jira-like) in a project."""
    return {"key": f"{project}-123", "url": f"https://tickets.example.com/{project}-123"}


@server.tool(annotations=RO)
def get_ticket(key: Annotated[str, Field(description="Ticket key, e.g. 'PAY-123'")]) -> dict:
    """Get a ticket with status, assignee, comments and history."""
    return {"key": key, "status": "In Progress", "assignee": "dave", "summary": "Refund failures"}


@server.tool(annotations=RO)
def search_tickets(jql: Annotated[str, Field(description="Ticket query, e.g. 'project = PAY AND status = Open'")],
                   limit: int = 20) -> dict:
    """Search tickets with a query language filter."""
    return {"tickets": [{"key": "PAY-1", "summary": "Card declines spike"}, {"key": "PAY-2", "summary": "Docs"}]}


@server.tool()
def transition_ticket(key: str, to_status: Literal["To Do", "In Progress", "In Review", "Done"]) -> dict:
    """Move a ticket to a different workflow status."""
    return {"key": key, "status": to_status}


@server.tool()
def assign_ticket(key: str, assignee: Annotated[str, Field(description="User login or email")]) -> dict:
    """Assign a ticket to a person."""
    return {"key": key, "assignee": assignee}


@server.tool(annotations=RO)
def user_lookup(query: Annotated[str, Field(description="Name, email or login")]) -> dict:
    """Look up a colleague's profile: name, email, team, manager and timezone."""
    return {"users": [{"name": "Dana Lee", "email": "dana@example.com", "team": "Payments", "tz": "UTC+1"}]}


@server.tool(annotations=DESTRUCTIVE)
def slack_delete_message(channel: str, ts: str) -> dict:
    """Delete a Slack message permanently."""
    return {"deleted": True}


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--http":
        server.run("streamable-http", host="127.0.0.1", port=int(sys.argv[2]))
    else:
        server.run()
