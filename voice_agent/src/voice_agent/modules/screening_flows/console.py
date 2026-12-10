"""Format live Flows routing events for the local terminal."""

import json
import logging

ATTEMPT_PREFIX_LENGTH = 8
RESET_COLOR = "\x1b[0m"


LOG_FIELDS = (
    "request_id",
    "method",
    "route",
    "status",
    "duration_ms",
    "attempt_id",
    "job_id",
    "job_type",
    "error",
    "latency_ms",
    "played",
    "queued",
    "cached",
    "question_position",
    "current_position",
    "target_position",
    "resolved_count",
    "resolution",
    "reason",
    "fatal",
    "stream_id",
    "metric_type",
    "metric",
)


class EventFormatter(logging.Formatter):
    """Emit the selected metadata without copying provider payloads into logs."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialize the service event and its supported fields."""
        fields = {key: record.__dict__[key] for key in LOG_FIELDS if key in record.__dict__}
        return json.dumps(
            {
                "event": record.getMessage(),
                "level": record.levelname,
                **fields,
            }
        )


class FlowsConsoleFormatter(EventFormatter):
    """Make the call route readable while retaining JSON for service events."""

    def __init__(self, *, color: bool) -> None:
        super().__init__()
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        """Render routing metadata without including speech or tool arguments."""
        info = record.__dict__
        node = info.get("node") or "-"
        action = info.get("action")
        match record.getMessage():
            case "screening_flow_node":
                label, color = "NODE", "\x1b[36m"
                message = f"{info.get('previous_node') or 'start'} -> {node}"
                if action:
                    message += f" via {action}"
            case "screening_flow_tool_called":
                label, color = "TOOL", "\x1b[35m"
                message = f"{node} | {action}()"
            case "screening_guard_checked":
                label, color = "GUARD", "\x1b[90m"
                message = f"checked {node}"
            case "screening_supervisor_routed":
                label, color = "ROUTE", "\x1b[33m"
                message = f"{node} -> {action}" if action else f"{node} | no current action"
            case "screening_call_ended":
                label, color = (
                    "END",
                    "\x1b[32m" if info.get("outcome") == "completed" else "\x1b[31m",
                )
                message = (
                    f"{info.get('reason')} ({info.get('outcome')}) | {info.get('reason_text')}"
                )
            case _:
                return super().format(record)

        stamp = self.formatTime(record, "%H:%M:%S")
        attempt = str(info.get("attempt_id") or "-")[:ATTEMPT_PREFIX_LENGTH]
        turn = info.get("turn", "-")
        question = info.get("question_position") or "-"
        detail = f"[{label:5}] call={attempt} turn={turn} q={question} | {message}"
        if self.color:
            detail = f"{color}{detail}{RESET_COLOR}"
        return f"{stamp}.{int(record.msecs):03d} {detail}"
