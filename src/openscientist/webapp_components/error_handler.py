"""
Error parsing and user-friendly message generation for OpenScientist web interface.

Parses raw error messages (API responses, JSON output, etc.) and provides
categorized, actionable error information for display to users.
"""

import json
import re
from typing import Any

from openscientist.job.types import AGENT_TIMEOUT_PREFIX

# Error category constants
CATEGORY_CONFIGURATION = "configuration"
CATEGORY_PROVIDER = "provider"
CATEGORY_RUNTIME = "runtime"
CATEGORY_SERVER = "server"
CATEGORY_UNKNOWN = "unknown"

_TEXT_PATTERN = r'"text"\s*:\s*"([^"]+)"'
_SENTENCE_END_PATTERN = r"\.(?=\s|$)"
_ERROR_PATTERN = rf'(?:API Error|Error):\s*(.+?)(?:{_SENTENCE_END_PATTERN}|(?=\n)|$|")'
_RAISED_IN_PATTERN = r" \(raised in \S+ at \S+:\d+\)"
_API_ERROR_BODY_PATTERN = r"(API Error: \d{3}) (?={)"
_RESULT_PATTERN = r'"result"\s*:\s*"([^"]+)"'
_CREDENTIALS_PATTERN = r"authentication|api[ _-]key"
_RATE_LIMIT_PATTERN = r"rate[ _-]limit"
# As budget.py words it, or CostView.redact for a reader who may not see the amounts
_PROJECT_LIMIT_PATTERN = r"project (?:monthly|24-hour) spend limit|the project reached its (?:monthly|24-hour) cost limit"
_UNPRICED_MODEL_PATTERN = r"has no known price"
_REFUSED_CALL_PATTERN = f"{_CREDENTIALS_PATTERN}|{_RATE_LIMIT_PATTERN}"
_JOB_TIMEOUT = AGENT_TIMEOUT_PREFIX.lower()
_TOO_LONG_PATTERN = (
    r"prompt (?:is|was) too long|(?:room in the model's|exceeds the) context window"
    r"|context_length_exceeded|maximum context length|available context size"
)
_SERVER_FAULT_PATTERN = (
    r"agent image could not be pulled|the launcher at \S+ could not be reached"
    r"|the jobs filesystem|no space left on device"
)
_COMMON_ERROR_INDICATORS = [
    "does not exist",
    "not found",
    "failed",
    "permission denied",
    "access denied",
    "timeout",
    "connection refused",
]


def _extract_text_field_error(raw_error: str) -> str | None:
    """Extract useful error text from JSON `text` fields."""
    matches = re.findall(_TEXT_PATTERN, raw_error)
    if not matches:
        return None

    for match in matches:
        if "API Error:" in match or "Error:" in match:
            return str(match)

    for match in matches:
        if len(match) > 20 and not match.startswith(("session_id", "uuid", "type")):
            return str(match)

    return None


def _extract_project_limit(raw_error: str) -> str | None:
    """Extract the sentence naming the project spend limit that was reached."""
    limit = re.search(rf"(?:{_PROJECT_LIMIT_PATTERN}).*?\.(?!\d)", raw_error, re.IGNORECASE)
    return limit.group(0) if limit else None


def _extract_unpriced_model(raw_error: str) -> str | None:
    """Extract the sentence naming the model without a price, whose name can hold dots."""
    refusal = re.search(rf"Model \S+ {_UNPRICED_MODEL_PATTERN}[^.]*\.", raw_error)
    return refusal.group(0) if refusal else None


def _extract_api_error_body(raw_error: str) -> str | None:
    """Extract the type and message from the JSON body of an API error."""
    status = re.search(_API_ERROR_BODY_PATTERN, raw_error)
    if status is None:
        return None
    try:
        body, _ = json.JSONDecoder().raw_decode(raw_error, status.end())
    except (ValueError, RecursionError):
        return None
    error = body.get("error")
    if not isinstance(error, dict) or not error.get("message"):
        return None
    parts = [error.get("type"), error["message"]]
    return f"{status.group(1)} {': '.join(str(part) for part in parts if part)}"


def _extract_direct_error(raw_error: str) -> str | None:
    """Extract direct API/Error pattern from plain text."""
    error_match = re.search(_ERROR_PATTERN, raw_error, re.IGNORECASE)
    if error_match:
        return error_match.group(0)
    return None


def _extract_result_field_error(raw_error: str) -> str | None:
    """Extract error from JSON `result` field."""
    result_match = re.search(_RESULT_PATTERN, raw_error)
    if result_match:
        return result_match.group(1)
    return None


def _extract_common_indicator_error(raw_error: str) -> str | None:
    """Extract sentence containing common error indicator."""
    lowered = raw_error.lower()
    for indicator in _COMMON_ERROR_INDICATORS:
        if indicator not in lowered:
            continue
        for sentence in re.split(_SENTENCE_END_PATTERN, raw_error):
            if indicator in sentence.lower():
                return sentence.strip()
    return None


def _truncate_error(raw_error: str) -> str:
    """Return short user-facing fallback error text."""
    if len(raw_error) <= 200:
        return raw_error

    for line in raw_error.split("\n"):
        if len(line) > 20 and not line.startswith(("{", "[", " ")):
            return line.strip()[:200] + "..."
    return raw_error[:200] + "..."


def extract_error_message(raw_error: str) -> str:
    """
    Extract the actual error message from raw error output.

    API errors often contain JSON blobs with nested content arrays.
    This function extracts the meaningful error text from those structures.

    Args:
        raw_error: Raw error string, potentially containing JSON

    Returns:
        Extracted error message, or original if no pattern matched
    """
    if not raw_error:
        return "Unknown error"

    return (
        _extract_project_limit(raw_error)
        or _extract_unpriced_model(raw_error)
        or _extract_text_field_error(raw_error)
        or _extract_api_error_body(raw_error)
        or _extract_direct_error(raw_error)
        or _extract_result_field_error(raw_error)
        or _extract_common_indicator_error(raw_error)
        or _truncate_error(raw_error)
    )


def categorize_error(error_msg: str) -> str:
    """
    Categorize an error message into one of several types.

    Args:
        error_msg: Error message to categorize

    Returns:
        Category constant (CATEGORY_*)
    """
    error_lower = error_msg.lower()

    if re.search(_TOO_LONG_PATTERN, error_lower):
        return CATEGORY_RUNTIME

    # Configuration errors: missing files, paths, permissions
    config_patterns = [
        "does not exist",
        "not found",
        "not_found_error",
        "permission denied",
        "access denied",
        "no such file",
        "invalid path",
        "credentials.json",
        ".env",
        "configuration",
        "not configured",
    ]

    for pattern in config_patterns:
        if pattern in error_lower:
            return CATEGORY_CONFIGURATION

    # Provider errors: API keys, quotas, billing
    if re.search(f"{_REFUSED_CALL_PATTERN}|{_PROJECT_LIMIT_PATTERN}", error_lower):
        return CATEGORY_PROVIDER
    provider_patterns = [
        "quota",
        "budget",
        "billing",
        "exceeded",
        "insufficient",
        "unauthorized",
        "forbidden",
    ]

    for pattern in provider_patterns:
        if pattern in error_lower:
            return CATEGORY_PROVIDER

    # Runtime errors: MCP servers, subprocesses, timeouts
    runtime_patterns = [
        "mcp",
        "server",
        "subprocess",
        "timeout",
        _JOB_TIMEOUT,
        "connection",
        "failed to start",
        "crashed",
        "killed",
        "terminated",
    ]

    for pattern in runtime_patterns:
        if pattern in error_lower:
            return CATEGORY_RUNTIME

    return CATEGORY_UNKNOWN


def get_actionable_steps(category: str, error_msg: str) -> list[str]:
    """
    Get actionable steps based on error category and specific error message.

    Args:
        category: Error category from categorize_error()
        error_msg: The actual error message

    Returns:
        List of actionable step strings
    """
    error_lower = error_msg.lower()

    return _get_steps_for_category(category, error_lower)


_NEW_JOB = "Start a new job with the same question and files"
_NEW_JOB_ONCE_FIXED = f"{_NEW_JOB} once this is fixed"
_CONTACT_IF_PERSISTS = (
    "If the problem persists, contact your administrator with the error details below"
)
_ADMIN_FIRST_STEPS = [
    "Contact your administrator with the error details below",
    _NEW_JOB_ONCE_FIXED,
]
_RATE_LIMIT_STEPS = [
    "Wait a few minutes, then start a new job with the same question and files",
    "If the problem persists, start a new job with fewer iterations",
    "Contact your administrator about rate limit increases",
]


def _configuration_steps(error_lower: str) -> list[str]:
    """Get actionable steps for configuration errors."""
    if "credentials.json" in error_lower:
        contact = "Contact your administrator to set up the Google Cloud credentials"
    elif ".env" in error_lower:
        contact = "Contact your administrator to check the server's .env file"
    elif "permission denied" in error_lower:
        contact = "Contact your administrator to check the file permissions on the server"
    else:
        return _ADMIN_FIRST_STEPS
    return [contact, _NEW_JOB_ONCE_FIXED]


def _provider_steps(error_lower: str) -> list[str]:
    """Get actionable steps for cloud provider errors."""
    if re.search(_UNPRICED_MODEL_PATTERN, error_lower):
        return [
            "Contact your administrator to choose a model with a known price or remove the budget limits",
            _NEW_JOB_ONCE_FIXED,
        ]
    if re.search(f"budget|quota|{_PROJECT_LIMIT_PATTERN}", error_lower):
        return [
            "Contact your administrator to increase the budget limits",
            "Start a new job with fewer iterations once there is budget",
        ]
    if re.search(_CREDENTIALS_PATTERN, error_lower):
        return [
            "Contact your administrator to update the API credentials",
            _NEW_JOB_ONCE_FIXED,
        ]
    if re.search(_RATE_LIMIT_PATTERN, error_lower):
        return _RATE_LIMIT_STEPS
    return [
        "Contact your administrator to check the cloud provider's credentials and billing",
        _NEW_JOB_ONCE_FIXED,
    ]


def _runtime_steps(error_lower: str) -> list[str]:
    """Get actionable steps for runtime errors."""
    if re.search(_TOO_LONG_PATTERN, error_lower):
        return [
            "Start a new job with a simpler question or fewer iterations",
            "If the problem persists, contact your administrator about a model with a larger context window",
        ]
    if _JOB_TIMEOUT in error_lower:
        return [
            "Start a new job with a simpler question or fewer iterations",
            "Contact your administrator about a longer time limit",
        ]
    if "timeout" in error_lower and "mcp" not in error_lower:
        return [
            "Start a new job with a simpler question or fewer iterations",
            _CONTACT_IF_PERSISTS,
        ]
    return [_NEW_JOB, _CONTACT_IF_PERSISTS]


def _unknown_steps() -> list[str]:
    """Get actionable steps for unknown errors."""
    return [_NEW_JOB, _CONTACT_IF_PERSISTS]


def _get_steps_for_category(category: str, error_lower: str) -> list[str]:
    """Dispatch actionable steps generation by category."""
    if category == CATEGORY_CONFIGURATION:
        return _configuration_steps(error_lower)
    if category == CATEGORY_PROVIDER:
        return _provider_steps(error_lower)
    if category == CATEGORY_RUNTIME:
        return _runtime_steps(error_lower)
    if category == CATEGORY_SERVER:
        return _ADMIN_FIRST_STEPS
    return _unknown_steps()


def get_user_friendly_error(raw_error: str) -> dict[str, Any]:
    """
    Parse a raw error and return user-friendly error information.

    Combines error extraction, categorization, and actionable step generation.

    Args:
        raw_error: Raw error string from job execution

    Returns:
        Dict with keys:
            - category: Error category string
            - title: Short, user-friendly title
            - message: Clear explanation of what went wrong
            - steps: List of actionable steps to resolve
            - raw: Original raw error for technical details
            - contact_admin: Boolean indicating if admin contact is needed
    """
    if not raw_error:
        return {
            "category": CATEGORY_UNKNOWN,
            "title": "Unknown error",
            "message": "The job failed but no error details were recorded.",
            "steps": ["Contact your administrator with the job ID"],
            "raw": "",
            "contact_admin": True,
        }

    # Extract the actual error message from JSON/CLI output
    error_msg = extract_error_message(raw_error)
    # A function or file name, such as budget.py, says nothing about the kind of error
    cause = re.sub(_RAISED_IN_PATTERN, "", raw_error)
    cause_msg = extract_error_message(cause)

    # The extracted message can end before the words naming a server fault
    if re.search(_SERVER_FAULT_PATTERN, raw_error, re.IGNORECASE):
        category = CATEGORY_SERVER
    else:
        category = categorize_error(cause_msg)
    steps = get_actionable_steps(category, cause_msg)
    # The extracted message can leave out the part of an API error naming its type
    if category == CATEGORY_UNKNOWN and re.search(_REFUSED_CALL_PATTERN, cause, re.IGNORECASE):
        category = CATEGORY_PROVIDER
        steps = get_actionable_steps(category, cause)

    # Generate user-friendly title and message based on category
    if category == CATEGORY_CONFIGURATION:
        title = "Configuration error"
        message = "OpenScientist could not start due to missing or incorrect configuration. This typically requires administrator intervention to resolve."
    elif category == CATEGORY_PROVIDER:
        title = "Cloud provider error"
        message = (
            "There was an issue with your cloud provider (authentication, billing, or quotas)."
        )
    elif category == CATEGORY_SERVER:
        title = "Server error"
        message = "The OpenScientist server has a problem that stops jobs from running."
    elif _JOB_TIMEOUT in error_msg.lower():
        title = "Job timed out"
        message = "The job ran longer than its time limit."
    elif re.search(_TOO_LONG_PATTERN, error_msg, re.IGNORECASE):
        title = "Job too long for the model"
        message = "The job gathered more text than its model can read at once."
    elif category == CATEGORY_RUNTIME:
        title = "Runtime error"
        message = "OpenScientist encountered an error during execution. This may be temporary - try running the job again."
    else:
        title = "Unexpected error"
        message = "An unexpected error occurred during job execution."

    # Determine if admin contact is needed, which waiting out a rate limit may avoid
    contact_admin = steps != _RATE_LIMIT_STEPS and category in [
        CATEGORY_CONFIGURATION,
        CATEGORY_PROVIDER,
        CATEGORY_SERVER,
    ]

    return {
        "category": category,
        "title": title,
        "message": message,
        "extracted_error": error_msg,
        "steps": steps,
        "raw": raw_error,
        "contact_admin": contact_admin,
    }
