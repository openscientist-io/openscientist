"""The signed-in user's own settings."""

import logging
from uuid import UUID

from nicegui import app, ui

from openscientist.auth import require_auth
from openscientist.auth.account import (
    ADMINISTRATOR_REFUSAL,
    AdministratorAccountError,
    delete_account,
)
from openscientist.webapp_components.components.common import (
    render_dialog_actions,
    render_page_title,
)
from openscientist.webapp_components.components.dialogs import render_dialog_title
from openscientist.webapp_components.components.navigation import render_navigator, sign_out
from openscientist.webapp_components.utils import in_page_client
from openscientist.webapp_components.utils.permissions import revalidate_session

logger = logging.getLogger(__name__)


@in_page_client
async def _confirm_delete_account(user_id: str, dialog: ui.dialog) -> None:
    """Delete the caller's account once their session survives a re-check, then sign out."""
    caller = await revalidate_session()
    if caller is None or caller["user_id"] != user_id:
        ui.notify("Your session is no longer valid. Please sign in again.", type="negative")
        return
    from openscientist import web_app

    try:
        await delete_account(UUID(user_id), web_app.get_job_manager())
    except AdministratorAccountError as error:
        ui.notify(str(error), type="negative")
        return
    except Exception as error:
        logger.error("Failed to delete account %s: %s", user_id, error, exc_info=True)
        ui.notify("Failed to delete your account. Please try again.", type="negative")
        return
    dialog.close()
    sign_out()


def _open_delete_account_dialog(user_id: str, email: str) -> None:
    async def do_delete() -> None:
        await _confirm_delete_account(user_id, dialog)

    with ui.dialog() as dialog, ui.card().classes("w-[32rem] max-w-full"):
        render_dialog_title(dialog, "Delete account").classes("text-lg font-bold")
        ui.label(
            "This permanently deletes your account, every job you own with its files and "
            "findings, your API keys and the feedback you sent. It cannot be undone."
        ).classes("text-sm")
        confirmation = ui.input(label=f"Type {email} to confirm").props("outlined dense")
        confirmation.classes("w-full")
        confirm = render_dialog_actions(
            on_confirm=do_delete,
            on_cancel=dialog.close,
            confirm_label="Delete account permanently",
            confirm_props="color=negative",
        )
        confirm.bind_enabled_from(confirmation, "value", backward=lambda typed: typed == email)
    dialog.open()


def _render_account_tab(user_id: str, email: str, is_admin: bool) -> None:
    with ui.card().classes("w-full border border-red-300"):
        ui.label("Delete account").classes("text-lg font-bold text-red-700")
        if is_admin:
            ui.label(ADMINISTRATOR_REFUSAL).classes("text-sm")
            return
        ui.label(
            "Permanently delete your account and everything it owns: your jobs with their "
            "files and findings, your API keys and the feedback you sent."
        ).classes("text-sm")
        ui.button(
            "Delete my account",
            icon="delete_forever",
            on_click=lambda: _open_delete_account_dialog(user_id, email),
        ).props("color=negative")


@ui.page("/settings")
@require_auth
async def user_settings_page() -> None:
    """The settings page of the signed-in user."""
    ui.page_title("Settings - OpenScientist")
    render_navigator(active_page="settings")
    render_page_title("Settings")
    user = app.storage.user

    with ui.column().classes("w-full max-w-5xl mx-auto px-4 gap-4"):
        with ui.tabs().classes("w-full") as tabs:
            account_tab = ui.tab("Account", icon="person")
        with ui.tab_panels(tabs, value=account_tab).classes("w-full"):
            with ui.tab_panel(account_tab).classes("gap-4"):
                with ui.card().classes("w-full"):
                    ui.label(user["name"]).classes("text-lg font-bold")
                    ui.label(user["email"]).classes("text-sm text-gray-600")
                _render_account_tab(user["user_id"], user["email"], user["is_admin"])
