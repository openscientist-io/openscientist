"""The draft of the New job form, kept in the sessionStorage of its browser tab."""

import json
from collections.abc import Mapping

from nicegui import ui

_READ_DRAFT = "JSON.parse(sessionStorage.getItem('new-job-draft'))"
CLEAR_DRAFT = "sessionStorage.removeItem('new-job-draft');"
_READ_TIMEOUT = 30.0


def keep_job_draft(user_id: str, fields: Mapping[str, ui.textarea | ui.number | ui.switch]) -> None:
    """Fill the fields from the user's draft in this tab, and save each one as it is edited.

    The browser saves on its own, because edits made while the connection is down never reach
    the server when the page then reloads.
    """
    user = json.dumps(user_id)
    for name, field in fields.items():
        field.on(
            f"update:{field.VALUE_PROP}",
            js_handler=f"""(value) => {{
                const draft = {_READ_DRAFT};
                const values = draft?.user === {user} ? draft.values : {{}};
                values[{json.dumps(name)}] = value;
                sessionStorage.setItem("new-job-draft", JSON.stringify({{user: {user}, values}}));
            }}""",
        )

    async def restore() -> None:
        try:
            draft = await ui.run_javascript(_READ_DRAFT, timeout=_READ_TIMEOUT)
        except TimeoutError:
            return
        if draft is None or draft["user"] != user_id:
            return
        for name, value in draft["values"].items():
            field = fields[name]
            if not isinstance(field, ui.number):
                field.value = value
            elif value:
                field.value = float(value)
                field.sanitize()

    ui.timer(0, restore, once=True)
