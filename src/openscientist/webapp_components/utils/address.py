"""Page state kept in the query string, so a reload, Back and a shared link return to it."""

from urllib.parse import urlencode

from nicegui import ui
from nicegui.elements.tabs import Tab

_LONGEST_VALUE = 200
"""A longer value stays out of the address, which servers and cookies cap."""


class PageAddress:
    """The query string of the page being built. A change replaces the current
    history entry, so Back still leaves the page."""

    def __init__(self) -> None:
        request = ui.context.client.request
        self._path = request.url.path
        self._values = dict(request.query_params)

    def get(self, name: str) -> str:
        """The value of ``name``, written by whoever made the link, or the
        empty string. PostgreSQL refuses the null character, so it is dropped."""
        return self._values.get(name, "").replace("\0", "")

    def set(self, name: str, value: str) -> None:
        """Show ``value`` in the address, the empty string removing ``name``."""
        if len(value) > _LONGEST_VALUE:
            value = ""
        if value == self._values.get(name, ""):
            return
        self._values[name] = value
        query = urlencode(
            {key: kept for key, kept in self._values.items() if kept}, errors="replace"
        )
        ui.navigate.history.replace(f"{self._path}?{query}" if query else self._path)

    def keep_open_tab(self, tabs: ui.tabs) -> None:
        """Open the tab the address names and keep the address on the open one.

        The tab already selected is the default, which the address leaves out
        and which opens when the named tab is unknown or disabled. Call this
        after the handlers that fill a tab on its first visit are in place.
        """
        names = {
            tab.props["name"]
            for tab in tabs.default_slot.children
            if isinstance(tab, Tab) and not tab.props.get("disable")
        }
        default = tabs.value.props["name"] if isinstance(tabs.value, Tab) else tabs.value

        def remember(tab: object) -> None:
            known = isinstance(tab, str) and tab in names and tab != default
            self.set("tab", str(tab) if known else "")

        asked = self.get("tab")
        if asked in names:
            tabs.set_value(asked)
        remember(asked)
        tabs.on_value_change(lambda event: remember(event.value))
