"""Chat tab: the research assistant conversation UI."""

import logging
from uuid import UUID

from nicegui import ui

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.auth import is_current_user_admin
from openscientist.database.models import JobChatMessage
from openscientist.database.rls import set_current_user
from openscientist.database.session import get_session_ctx
from openscientist.exceptions import BudgetExceededError, ChatStoppedError
from openscientist.job.types import JobStatus
from openscientist.job_chat import (
    ChatAdmissionError,
    ChatResponseTooLargeError,
    get_chat_history,
    has_older_chat_message,
    send_chat_message,
)
from openscientist.webapp_components.components.agent_markdown import render_agent_markdown
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import render_thinking_status
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils import (
    ClientGuard,
    safe_run_javascript,
)
from openscientist.webapp_components.utils.permissions import current_job_access

logger = logging.getLogger(__name__)

_PAGE_SIZE = 50

_CHAT_STYLES = """
<style>
    .chat-bubble-user {
        background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        border-radius: 18px 18px 4px 18px;
        padding: 12px 16px;
        color: white;
        max-width: 85%;
        margin-left: auto;
        word-wrap: break-word;
        box-shadow: 0 2px 8px rgba(102, 126, 234, 0.3);
    }
    .chat-bubble-assistant {
        background: linear-gradient(135deg, #e0f2fe 0%, #cffafe 100%);
        border-radius: 18px 18px 18px 4px;
        padding: 12px 16px;
        color: #0c4a6e;
        max-width: 85%;
        word-wrap: break-word;
        box-shadow: 0 2px 8px rgba(14, 116, 144, 0.15);
        border: 1px solid #a5f3fc;
    }
    .chat-bubble-assistant .markdown-body {
        background: transparent !important;
    }
    /* NiceGUI sizes markdown for a page (h1 is 3rem, lists indent 2.5rem), and
       a bubble holds text-sm text, so headings step up from the bubble's own
       size and lists indent only as far as their markers need. */
    .chat-bubble-assistant .nicegui-markdown :is(h1, h2, h3, h4, h5, h6) {
        line-height: 1.4;
        margin: 0.9em 0 0.35em;
        font-weight: 600;
    }
    .chat-bubble-assistant .nicegui-markdown :is(h1, h2, h3, h4, h5, h6):first-child {
        margin-top: 0;
    }
    .chat-bubble-assistant .nicegui-markdown h1 { font-size: 1.125rem; font-weight: 700; }
    .chat-bubble-assistant .nicegui-markdown h2 { font-size: 1rem; font-weight: 700; }
    .chat-bubble-assistant .nicegui-markdown h3 { font-size: 0.9375rem; }
    .chat-bubble-assistant .nicegui-markdown :is(h4, h5, h6) { font-size: 0.875rem; }
    .chat-bubble-assistant .nicegui-markdown ul { padding-inline-start: 1.25rem; }
    .chat-bubble-assistant .nicegui-markdown ol { padding-inline-start: 1.5rem; }
    .chat-container {
        background: linear-gradient(180deg, #fafbfc 0%, #f0f2f5 100%);
        border-radius: 12px;
        border: 1px solid #e1e4e8;
    }
    .chat-input-container {
        background: white;
        border-radius: 24px;
        border: 2px solid #e1e4e8;
        transition: border-color 0.2s, box-shadow 0.2s;
        min-height: 48px;
    }
    .chat-input-container:focus-within {
        border-color: #667eea;
        box-shadow: 0 0 0 3px rgba(102, 126, 234, 0.1);
    }
    .chat-input-row {
        align-items: center !important;
    }
    .chat-send-btn {
        width: 48px !important;
        height: 48px !important;
        min-width: 48px !important;
        min-height: 48px !important;
    }
</style>
"""


_CHAT_SCROLL_OBSERVER_SCRIPT = """
if (!window._chatScrollObserver) {
    window._chatScrollObserver = new MutationObserver(() => {
        const el = document.querySelector('.chat-messages-scroll');
        if (el && el.getBoundingClientRect().width > 0) {
            window._chatScrollObserver.disconnect();
            window._chatScrollObserver = null;
            const scroll = () => {
                const c = el.querySelector('.q-scrollarea__container');
                if (c) c.scrollTop = c.scrollHeight;
            };
            [50, 150, 300].forEach(ms => setTimeout(scroll, ms));
        }
    });
    window._chatScrollObserver.observe(document.body, {
        childList: true, subtree: true, attributes: true
    });
}
"""


_CHAT_HEADER_SVG = """
<svg viewBox="0 0 100 100" width="28" height="28" xmlns="http://www.w3.org/2000/svg">
    <path d="M22 18 Q50 18 50 40 Q50 60 78 60 Q78 82 50 82 Q22 82 22 60"
          fill="none" stroke="#0891b2" stroke-width="10" stroke-linecap="round"/>
    <circle cx="22" cy="18" r="10" fill="#06b6d4"/>
    <circle cx="78" cy="60" r="10" fill="#06b6d4"/>
    <circle cx="22" cy="60" r="10" fill="#0e7490"/>
</svg>
"""


_CHAT_AVATAR_HTML = """
<div style="width: 32px; height: 32px; background: #e0f2fe; border-radius: 50%; padding: 4px; flex-shrink: 0;">
    <svg viewBox="0 0 100 100" width="24" height="24" xmlns="http://www.w3.org/2000/svg">
        <path d="M22 18 Q50 18 50 40 Q50 60 78 60 Q78 82 50 82 Q22 82 22 60"
              fill="none" stroke="#0891b2" stroke-width="12" stroke-linecap="round"/>
        <circle cx="22" cy="18" r="10" fill="#06b6d4"/>
        <circle cx="78" cy="60" r="10" fill="#06b6d4"/>
        <circle cx="22" cy="60" r="10" fill="#0e7490"/>
    </svg>
</div>
"""


def _chat_sound_script(sound_type: str) -> str:
    return f"""
    (function() {{
        try {{
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            const type = '{sound_type}';

            if (type === 'sound-send') {{
                const osc1 = ctx.createOscillator();
                const gain1 = ctx.createGain();
                osc1.connect(gain1);
                gain1.connect(ctx.destination);
                osc1.frequency.setValueAtTime(600, ctx.currentTime);
                osc1.frequency.exponentialRampToValueAtTime(900, ctx.currentTime + 0.08);
                osc1.type = 'sine';
                gain1.gain.setValueAtTime(0, ctx.currentTime);
                gain1.gain.linearRampToValueAtTime(0.15, ctx.currentTime + 0.02);
                gain1.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.12);
                osc1.start(ctx.currentTime);
                osc1.stop(ctx.currentTime + 0.15);
            }} else if (type === 'sound-receive') {{
                const osc1 = ctx.createOscillator();
                const osc2 = ctx.createOscillator();
                const gain1 = ctx.createGain();
                const gain2 = ctx.createGain();
                osc1.connect(gain1);
                osc2.connect(gain2);
                gain1.connect(ctx.destination);
                gain2.connect(ctx.destination);
                osc1.type = 'sine';
                osc2.type = 'sine';
                osc1.frequency.value = 880;
                osc2.frequency.value = 1100;
                gain1.gain.setValueAtTime(0, ctx.currentTime);
                gain1.gain.linearRampToValueAtTime(0.12, ctx.currentTime + 0.02);
                gain1.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.25);
                gain2.gain.setValueAtTime(0, ctx.currentTime + 0.08);
                gain2.gain.linearRampToValueAtTime(0.1, ctx.currentTime + 0.1);
                gain2.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.3);
                osc1.start(ctx.currentTime);
                osc2.start(ctx.currentTime + 0.08);
                osc1.stop(ctx.currentTime + 0.3);
                osc2.stop(ctx.currentTime + 0.35);
            }} else if (type === 'sound-error') {{
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.type = 'sine';
                osc.frequency.setValueAtTime(440, ctx.currentTime);
                osc.frequency.exponentialRampToValueAtTime(280, ctx.currentTime + 0.2);
                gain.gain.setValueAtTime(0, ctx.currentTime);
                gain.gain.linearRampToValueAtTime(0.12, ctx.currentTime + 0.02);
                gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.25);
                osc.start(ctx.currentTime);
                osc.stop(ctx.currentTime + 0.3);
            }}
        }} catch(e) {{}}
    }})();
    """


class _ChatTabController:
    def __init__(self, context: _JobDetailContext) -> None:
        self.context = context
        self.job_uuid = UUID(context.job_id)
        self.chat_scroll: ui.scroll_area | None = None
        self.status_container: ui.element | None = None
        self.chat_input: ui.textarea | None = None
        self.send_btn: ui.button | None = None
        self.load_earlier_btn: ui.button | None = None
        self._oldest_shown: JobChatMessage | None = None
        self._newest_shown: JobChatMessage | None = None
        self._pending_bubbles: list[ui.row] = []
        # The empty state or the load failure, shown while no message is.
        self._placeholder: ui.column | None = None
        # Says that a stored answer could not be read back.
        self._unread_notice: ui.column | None = None

    async def render(self) -> None:
        """Build the chat tab, loading the committed history before the page is sent."""
        if self.context.job_info.status != JobStatus.COMPLETED:
            ui.label("Chat will be available when the job completes.").classes(
                "text-gray-500 italic"
            )
            return

        ui.add_head_html(_CHAT_STYLES)
        self._render_shell()
        await self._render_messages()

        if self.context.can_edit:
            self._render_input_area()
            return
        ui.label("You have view-only access to this job.").classes(
            "text-sm text-gray-500 italic mt-4 text-center"
        )

    def _render_shell(self) -> None:
        with (
            ui.column()
            .classes("w-full max-w-4xl mx-auto chat-container p-4 flex flex-col flex-nowrap")
            .style("height: calc(100vh - 280px); min-height: 500px;")
        ):
            with ui.row().classes("w-full items-center gap-3 mb-4 pb-2 border-b"):
                ui.html(_CHAT_HEADER_SVG)
                ui.label("Research Assistant").classes("font-semibold text-gray-700")
                ui.label("Discuss your findings").classes("text-sm text-gray-500 ml-auto")

            self.load_earlier_btn = (
                ui.button("Load earlier messages", on_click=self._load_earlier)
                .props("flat dense")
                .classes("text-indigo-600 normal-case self-center hidden")
            )
            self.chat_scroll = (
                ui.scroll_area()
                .classes("w-full flex-grow px-2 chat-messages-scroll")
                .style("min-height: 400px; max-height: calc(100vh - 350px);")
            )
            ui.run_javascript(_CHAT_SCROLL_OBSERVER_SCRIPT)

            self.status_container = ui.element("div").classes("hidden")
            with self.status_container:
                render_thinking_status("Analyzing your message...")

    def _play_sound(self, sound_type: str) -> None:
        safe_run_javascript(_chat_sound_script(sound_type))

    def _scroll_to_bottom(self) -> None:
        safe_run_javascript(
            """
            setTimeout(() => {
                const el = document.querySelector('.chat-messages-scroll .q-scrollarea__container');
                if (el) el.scrollTop = el.scrollHeight;
            }, 100);
            """
        )

    def _render_message_bubble(self, role: str, content: str) -> ui.row:
        if role == "user":
            with (
                ui.row().classes("w-full justify-end mb-3") as bubble,
                ui.element("div").classes("chat-bubble-user"),
            ):
                ui.label(content).classes("text-sm")
            return bubble

        with ui.row().classes("items-start gap-2 mb-3") as bubble:
            ui.html(_CHAT_AVATAR_HTML)
            with ui.element("div").classes("chat-bubble-assistant"):
                render_agent_markdown(content).classes("text-sm")
        return bubble

    def _render_empty_state(self) -> None:
        with ui.column().classes("w-full items-center py-8"):
            ui.icon("chat_bubble_outline", size="xl").classes("text-gray-300 mb-4")
            if self.context.can_edit:
                ui.label("Start a conversation").classes("text-lg font-medium text-gray-600")
                ui.label("Ask questions about your research findings").classes(
                    "text-sm text-gray-400 mb-4"
                )
                with ui.column().classes("gap-2"):
                    for suggestion in [
                        "What are the main findings?",
                        "How strong is the evidence?",
                        "What should I investigate next?",
                    ]:
                        ui.button(
                            suggestion,
                            on_click=lambda s=suggestion: self._quick_send(s),
                        ).props("flat dense").classes("text-indigo-600 normal-case")
                return
            ui.label("No messages yet").classes("text-lg font-medium text-gray-600")
            ui.label("You have view-only access to this job.").classes("text-sm text-gray-400")

    async def _load_chat_messages(
        self,
        before: JobChatMessage | None = None,
        after: JobChatMessage | None = None,
    ) -> tuple[list[JobChatMessage], bool]:
        """The newest page of messages within the window ``before`` and
        ``after`` mark, and whether anything older than the oldest result exists."""
        async with get_session_ctx() as session:
            await set_current_user(session, UUID(self.context.user_id))
            messages = await get_chat_history(
                session, self.job_uuid, limit=_PAGE_SIZE, before=before, after=after
            )
            has_older = bool(messages) and await has_older_chat_message(
                session, self.job_uuid, messages[0]
            )
            return messages, has_older

    async def _render_messages(self) -> None:
        """The first render. The newest page of committed messages, the empty
        state when the job holds none, or a banner when they cannot be read."""
        guard = ClientGuard()
        if not guard.is_connected or self.chat_scroll is None:
            return

        try:
            messages, has_older = await self._load_chat_messages()
            # A send or another press of the retry may have shown them meanwhile.
            if not guard.is_connected or self._newest_shown is not None:
                return

            if messages:
                self._show_newest_page(messages, has_older)
            else:
                with self._new_placeholder(self.chat_scroll):
                    self._render_empty_state()
            self._scroll_to_bottom()
        except Exception as exc:
            logger.error("Failed to load chat history: %s", exc)
            if guard.is_connected and self._newest_shown is None:
                self._render_load_failure(self.chat_scroll)

    def _remove_placeholder(self) -> None:
        if self._placeholder is not None:
            self._placeholder.delete()
            self._placeholder = None

    def _new_placeholder(self, chat_scroll: ui.scroll_area) -> ui.column:
        self._remove_placeholder()
        with chat_scroll:
            self._placeholder = ui.column().classes("w-full")
        self._placeholder.move(chat_scroll, 0)
        return self._placeholder

    def _show_newest_page(self, messages: list[JobChatMessage], has_older: bool) -> None:
        """Replace the placeholder with ``messages``, above any message that is
        being sent or was not sent."""
        self._remove_placeholder()
        self._prepend_messages(messages)
        self._oldest_shown = messages[0]
        self._newest_shown = messages[-1]
        self._set_load_earlier_visible(has_older)

    def _render_load_failure(self, chat_scroll: ui.scroll_area) -> None:
        with self._new_placeholder(chat_scroll):
            self._render_retry_banner(
                "The chat messages could not be loaded",
                "They are not lost. Try again in a moment.",
                chat_scroll,
            )

    def _render_retry_banner(self, title: str, message: str, chat_scroll: ui.scroll_area) -> None:
        render_alert_banner(title=title, message=message, inset=False)
        ui.button(
            "Try again", icon="refresh", on_click=lambda: self._retry_load(chat_scroll)
        ).props("flat dense").classes("text-indigo-600 normal-case self-center")

    async def _retry_load(self, chat_scroll: ui.scroll_area) -> None:
        # Rendering deletes the pressed button, so the panel holds the context.
        with chat_scroll:
            if self._unread_notice is None:
                await self._render_messages()
            else:
                await self._show_answer(chat_scroll)

    def _remove_unread_notice(self) -> None:
        if self._unread_notice is not None:
            self._unread_notice.delete()
            self._unread_notice = None

    async def _show_answer(self, chat_scroll: ui.scroll_area) -> None:
        """Append a stored turn, or say that it could not be read back."""
        guard = ClientGuard()
        messages = await self._append_new_messages(chat_scroll)
        if messages is not None or not guard.is_connected:
            return
        self._remove_unread_notice()
        with chat_scroll, ui.column().classes("w-full") as self._unread_notice:
            self._render_retry_banner(
                "The answer could not be loaded",
                "It is not lost. Try again in a moment.",
                chat_scroll,
            )
        self._scroll_to_bottom()

    async def _append_new_messages(
        self, chat_scroll: ui.scroll_area
    ) -> list[JobChatMessage] | None:
        """Append the committed messages newer than the newest one shown and
        return them, or None when they cannot be read. Nothing already shown
        is replaced."""
        guard = ClientGuard()
        newest_shown = self._newest_shown
        try:
            messages, has_older = await self._load_chat_messages(after=newest_shown)
            if self._newest_shown is not newest_shown:
                # A retry or a send showed some of these messages meanwhile.
                return await self._append_new_messages(chat_scroll)
            if not guard.is_connected or not messages:
                return []

            self._remove_unread_notice()
            # The bubbles a send showed before its turn was committed give way
            # to the committed rows, which arrive in this window.
            for bubble in self._pending_bubbles:
                if not bubble.is_deleted:
                    bubble.delete()
            self._pending_bubbles = []
            if self._newest_shown is None:
                self._show_newest_page(messages, has_older)
            else:
                with chat_scroll:
                    for message in messages:
                        self._render_message_bubble(message.role, message.content)
                self._newest_shown = messages[-1]
            self._scroll_to_bottom()
            return messages
        except Exception as exc:
            logger.error("Failed to append new chat messages: %s", exc)
            return None

    async def _load_earlier(self) -> None:
        """Load the page of messages older than the oldest one shown."""
        if self.load_earlier_btn is None or not self.load_earlier_btn.enabled:
            return
        self.load_earlier_btn.disable()
        guard = ClientGuard()
        try:
            messages, has_older = await self._load_chat_messages(before=self._oldest_shown)
        finally:
            self.load_earlier_btn.enable()
        if not guard.is_connected or self.chat_scroll is None:
            return
        if not messages:
            self._set_load_earlier_visible(False)
            return
        self._prepend_messages(messages)
        self._oldest_shown = messages[0]
        self._set_load_earlier_visible(has_older)

    def _prepend_messages(self, messages: list[JobChatMessage]) -> None:
        """Insert ``messages`` above the currently shown list, in order."""
        if self.chat_scroll is None:
            return
        with self.chat_scroll, ui.column() as batch:
            for message in messages:
                self._render_message_bubble(message.role, message.content)
        for element in reversed(list(batch)):
            element.move(self.chat_scroll, 0)
        batch.delete()

    def _set_load_earlier_visible(self, visible: bool) -> None:
        if self.load_earlier_btn is None:
            return
        if visible:
            self.load_earlier_btn.classes(remove="hidden")
            return
        self.load_earlier_btn.classes(add="hidden")

    def _toggle_typing_indicator(self, visible: bool) -> None:
        if self.status_container is None:
            return
        if visible:
            self.status_container.classes(remove="hidden")
            return
        self.status_container.classes(add="hidden")

    def _read_input_message(self) -> str | None:
        if self.chat_input is None:
            return None
        message = (self.chat_input.value or "").strip()
        return message or None

    def _clear_input(self, guard: ClientGuard) -> None:
        if self.chat_input is None or self.send_btn is None:
            return
        self.chat_input.value = ""
        guard.run_javascript(
            "document.querySelector('textarea[placeholder=\"Ask about your research...\"]').value = ''"
        )
        self.send_btn.disable()

    async def _send_message_to_backend(self, message: str) -> None:
        async with get_session_ctx() as session:
            await set_current_user(session, UUID(self.context.user_id))
            await send_chat_message(
                session,
                self.job_uuid,
                message,
                self.context.job_dir,
                UUID(self.context.user_id),
            )

    def _return_unsent_message(
        self,
        message: str,
        bubble: ui.row,
        chat_input: ui.textarea,
        chat_scroll: ui.scroll_area,
    ) -> None:
        """Put a message that was not stored back in the input, or keep it in
        the chat as not sent when the input already holds newer text."""
        if bubble in self._pending_bubbles:
            self._pending_bubbles.remove(bubble)
        if not bubble.is_deleted:
            bubble.delete()
        if self._read_input_message() is None:
            chat_input.value = message
            return
        with chat_scroll, self._render_message_bubble("user", message).classes("gap-1"):
            ui.label("Not sent").classes("w-full text-right text-xs text-red-700")
        self._scroll_to_bottom()

    def _restore_input(self, guard: ClientGuard) -> None:
        if not guard.is_connected or self.send_btn is None or self.chat_input is None:
            return
        self.send_btn.enable()
        self.chat_input.run_method("focus")

    async def _send_message(self) -> None:
        access = await current_job_access(self.context.job_id, self.context.user_id)
        if access is None:
            ui.notify("You no longer have access to this job.", type="negative")
            return
        if not access.can_edit:
            ui.notify("You no longer have edit access to this job.", type="negative")
            return

        guard = ClientGuard()
        if not guard.is_connected or self.chat_scroll is None or self.chat_input is None:
            return

        message = self._read_input_message()
        if not message:
            return

        self._play_sound("sound-send")
        self._clear_input(guard)
        with self.chat_scroll:
            bubble = self._render_message_bubble("user", message)
        self._pending_bubbles.append(bubble)
        self._toggle_typing_indicator(True)
        self._scroll_to_bottom()

        try:
            await self._send_message_to_backend(message)
            if not guard.is_connected:
                return
            self._toggle_typing_indicator(False)
            self._play_sound("sound-receive")
            await self._show_answer(self.chat_scroll)
        except (
            BudgetExceededError,
            ChatAdmissionError,
            ChatResponseTooLargeError,
            ChatStoppedError,
        ) as exc:
            logger.warning("Chat turn refused: %s", exc)
            if guard.is_connected:
                self._toggle_typing_indicator(False)
                self._return_unsent_message(message, bubble, self.chat_input, self.chat_scroll)
                self._play_sound("sound-error")
                refusal_message = str(exc)
                if isinstance(exc, BudgetExceededError) and not await costs_visible(
                    is_current_user_admin()
                ):
                    refusal_message = hide_cost_amounts(refusal_message) or "Budget limit reached."
                ui.notify(refusal_message, type="negative")
        except Exception as exc:
            logger.error("Chat error: %s", exc, exc_info=True)
            if guard.is_connected:
                self._toggle_typing_indicator(False)
                # A failure while the commit is acknowledged leaves the turn stored.
                stored = await self._append_new_messages(self.chat_scroll)
                if not guard.is_connected or any(
                    row.role == "user" and row.content == message for row in stored or []
                ):
                    return
                self._return_unsent_message(message, bubble, self.chat_input, self.chat_scroll)
                self._play_sound("sound-error")
                ui.notify("An error occurred. Please try again.", type="negative")
        finally:
            self._restore_input(guard)

    async def _quick_send(self, message: str) -> None:
        if self.chat_input is None:
            return
        self.chat_input.value = message
        await self._send_message()

    def _render_input_area(self) -> None:
        with ui.row().classes("w-full max-w-3xl mx-auto gap-3 mt-4 chat-input-row"):
            with ui.element("div").classes("flex-grow chat-input-container flex items-center px-4"):
                self.chat_input = (
                    ui.textarea(placeholder="Ask about your research...")
                    .classes("flex-grow")
                    .props("borderless dense rows=1 autogrow input-class='text-sm py-3'")
                )

            self.send_btn = (
                ui.button(icon="send")
                .props('round color=indigo size=md aria-label="Send message"')
                .classes("shadow-lg chat-send-btn")
            )

        self.send_btn.on_click(self._send_message)
        # Enter alone sends, and the browser never inserts its newline. Enter
        # with Shift or any other modifier keeps the textarea's own behaviour.
        self.chat_input.on("keydown.enter.exact.prevent", self._send_message)


async def _render_chat_tab(context: _JobDetailContext) -> None:
    """Build the chat tab so the first HTML already carries the committed messages."""
    await _ChatTabController(context).render()
