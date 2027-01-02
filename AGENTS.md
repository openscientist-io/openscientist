# OpenScientist Development Guide

OpenScientist (Scientific Hypothesis Agent for Novel Discovery) is a web application that runs autonomous AI agents for scientific data analysis and hypothesis testing.

## Rules for Agents

Follow the pull request policy in [`CONTRIBUTING.md`](CONTRIBUTING.md#pull-requests). In particular:

- Never push, open pull requests or issues, or post comments, because the person you work for reviews and publishes everything.
- Never write pull request descriptions, issue bodies or replies to comments, and ask the person to write them instead.
- Keep each branch to one feature or fix, and put dependent work on its own stacked branch.
- Search the open issues and pull requests for the same work before starting.
- Leave unrelated refactors and formatting changes out of the branch.
- Write comments and docstrings only for what the code does not make evident.
- Test the real code and never a mock of it, and for a bug fix, watch the regression test fail before writing the fix.
- Remind the person to attach screenshots when the change touches the user interface.
- If the person cannot review the change, suggest that they open an issue written in their own words.
- If a request breaks one of these rules, stop and name the rule.

## Project Structure

```text
src/
├── openscientist/
│   ├── agent/            # AbstractAgent and the Claude Code, Codex and omp harnesses
│   ├── api/              # FastAPI REST endpoints
│   ├── auth/             # Authentication (OAuth, sessions, middleware)
│   ├── database/         # SQLAlchemy models and migrations
│   ├── job/              # Job lifecycle, scheduling, and types
│   ├── job_container/    # Container-per-job isolation
│   ├── orchestrator/     # Discovery orchestration (setup, iteration, report)
│   ├── providers/        # LLM providers (Anthropic, Vertex, OpenAI, Ollama, etc.)
│   ├── prompts/          # Agent system prompts
│   ├── pubmed_mirror/    # Optional local PubMed corpus for air-gapped jobs
│   ├── report/           # Report rendering to HTML and PDF
│   ├── transcript/       # One transcript schema for every harness
│   ├── webapp_components/# NiceGUI pages and components
│   ├── job_manager.py    # Starts, tracks and cancels jobs
│   ├── knowledge_state.py# A job's hypotheses, findings and literature
│   ├── llm_proxy.py      # Key-replacement proxy between job containers and the provider
│   ├── exec_broker.py    # Runs a job container's code without the Docker socket
│   ├── settings.py       # Pydantic settings
│   └── web_app/          # Main application, started by its __main__
├── openscientist_tools/  # MCP server with the agent's tools, run inside the job container
└── openscientist_executor/ # Runs model-written code inside the executor container
```

## Development Setup

```bash
# Install dependencies
uv sync

# Create the env files, generating the database passwords and the master secret
uv run openscientist setup

# Create the database logins, then migrate as openscientist_owner (OWNER_DATABASE_URL)
docker compose run --rm db-bootstrap
uv run alembic upgrade head

# Start development server (OPENSCIENTIST_DEV_MODE=true enables auto-reload)
uv run python -m openscientist.web_app
```

## Testing

```bash
# Run all tests
uv run pytest

# Run with coverage
uv run pytest --cov=src/openscientist
```

### Testing Conventions

**Use real database objects, not mocks.** Tests use testcontainers to spin up a real PostgreSQL database. Always create real SQLAlchemy model instances instead of mock classes:

```python
# GOOD: Create real database records
@pytest_asyncio.fixture
async def test_job(db_session: AsyncSession, webapp_user: User) -> Job:
    job = Job(
        owner_id=webapp_user.id,
        research_question="Test research question",
        status="pending",
    )
    db_session.add(job)
    await db_session.commit()
    return job

# BAD: Don't create mock classes that bypass the database
class MockJobInfo:  # Don't do this
    job_id = "fake-id"
    status = "pending"
```

**Test layout.** Most tests sit flat in `tests/` as `test_<module>.py`. Subpackages such as `agent/`, `openscientist_tools/`, `transcript/` and `webapp/` group related tests, with shared fixtures in the `conftest.py` files of `tests/`, `tests/openscientist_tools/` and `tests/webapp/`.

**NiceGUI browser simulation.** Use `user_simulation` for UI tests with `browser` as the variable name (not `user`, to avoid confusion with database User model):

```python
async with user_simulation(root=some_page) as browser:
    browser.http_client.cookies.set("session_token", session_token)
    await browser.open("/page")
    await browser.should_see("Expected content")
```

## Code Conventions

- **Python 3.12+** with type hints
- **Formatting**: `ruff format`
- **Linting**: `ruff check`
- **Type checking**: `uv run mypy src/openscientist/ tests/`, as CI runs it
- Use `pathlib.Path` over `os.path`
- Use f-strings for formatting
- Use pydantic for settings and validation

## UI Component Reuse

**Component reuse is critical.** All UI elements with similar functionality MUST use shared components from the `src/openscientist/webapp_components/components/` package (`agent_markdown`, `badges`, `banners`, `common`, `dialogs`, `job_table`, `navigation`, `notifications`, `paged_table`).

### Sentence Case

Buttons, tabs, titles, labels and every other interface text are in sentence case, as in `Share job`, and only names and abbreviations keep their capitals.

### Flat Surfaces

Cards, tables and buttons are flat with 4px corners, and cards and tables have a 1px grey border, all set for the whole app by `FLAT_SURFACE_STYLES` in `openscientist.webapp_components.components.common`. Only dialogs, menus, tooltips and toasts have a shadow, and a card with a coloured left edge colours that side alone, as in `border-l-4 border-l-red-500`.

### Error Banners

Use these instead of creating inline error displays:

```python
from openscientist.webapp_components.components.banners import (
    render_config_error_banner,  # Provider config errors
    render_alert_banner,         # Generic error/warning/info
)

# Provider configuration error (e.g., missing API key)
render_config_error_banner(provider_name, config_errors, show_back_button=False)

# Generic alert (severity: "error", "warning", "info")
render_alert_banner(
    title="Something went wrong",
    message="Detailed explanation here",
    severity="error",
    details=["Detail 1", "Detail 2"],
)
```

### Status Badges

Use `render_status_cell_slot()` for job status display in tables and `STATUS_COLORS` elsewhere.

### Paged Tables

A table over a database list that can grow uses `PagedTable` from `openscientist.webapp_components.components.paged_table`. Its loader takes the search text, an offset and a limit and returns a `TablePage` with one page of rows and the total from a SQL count (`count_rows` in `openscientist.database.paging`), so the browser only ever holds one page. A short list inside a page, such as a job's datasets, passes `preview` to show only its first rows behind a Show more button.

Every table fits its screen without scrolling sideways. A phone shows the tick box, the name and the status, a tablet the columns that fit beside them, and a wider screen the rest. Spread `shown_from` from the same module into a column's definition to say from which screen it is shown, `"tablet"` (768px), `"laptop"` (1024px) or `"desktop"` (1280px), as in `{"name": "owner", ..., **shown_from("tablet")}`. The tick box, the name and the status are never hidden, and neither is an actions column where one remains. Pass `wraps=True` for names and other text that can be long, as in `shown_from("phone", wraps=True)`. Where the Job ID badge is hidden, the title links to the job with `render_job_title_slot` from `openscientist.webapp_components.components.job_table`. A table whose button acts on one user renders the name with `render_user_name_slot` from `openscientist.webapp_components.components.common`, which puts the email under it on a phone.

Rows are acted on through tick boxes, not an actions column. Pass `dense=True`, `selection="multiple"` and `ticked_actions`, a list of `TickedAction` from the same module. Each is an icon button beside the search box whose badge counts the ticked rows it acts on. `applies` leaves out the rows it cannot act on, such as a revoked key, and `unless_one` limits it to a single row and gives the tooltip shown otherwise. Its handler receives the keys of those rows as the browser sent them, so it reads the rows again and checks the caller's rights on each one. Pass `row_name` when the first column does not name the row, since each tick box is named after it for screen readers. A table that reloads by itself passes `existing`, so that a ticked row that is gone stops counting. Call `clear_selection()` once an action has run. A list whose reader may act on no row gets no tick boxes.

Ask before an action that cannot be undone with `open_confirm_dialog` from `openscientist.webapp_components.components.dialogs`, passing the names of the rows as `items`, and report the result with `notify_outcome`, which names the rows that stayed. Where each row is changed on its own, `change_each` from the same module runs the change on every row, so that one failure does not stop the others, and reports the result. Pass `typed`, such as an account's email, to ask for that text before the action can be confirmed. A dialog with its own layout passes it to `render_dialog_actions` instead.

### Table Search

Every table has the search box from `render_table_search` in `openscientist.webapp_components.components.common` directly above it. The box starts hidden, and the page shows it only while the unfiltered list has rows, so an empty list offers nothing to search. `PagedTable` renders and shows it itself. A table fetched from the database passes `on_search` and matches with `contains` from `openscientist.database.search`, which escapes `%` and `_`. Each searched column needs a trigram index (`gin_trgm_ops`), and a search across a join is a `union` of one select per table so each table uses its own index. A table whose rows are all in the browser binds its filter to the box instead.

Actions on a table, such as creating a row, are icon buttons at the right end of the search box's row, never labelled buttons or a form above it. Render each with `render_search_action`, `TickedAction` when it acts on the ticked rows, or `CountedAction` when it acts on another number of rows, inside `render_search_actions()`, and pass that row to `PagedTable` as `beside_search`. Fields the action needs go in a dialog the button opens.

### State in the Address

Tabs and searches a reload, Back or a shared link should return to are kept in the query string with `PageAddress` from `openscientist.webapp_components.utils.address`. Select the default tab, then call `keep_open_tab(tabs)`. A `PagedTable` takes `search=address.get(name)` and `on_search=partial(address.set, name)`. To show such a page again, use `ui.navigate.reload()`, since navigating to its bare path drops the state.

### Icons

Icons are Material icons, and Font Awesome is only for file types and the icons the agent writes. Use the icon a thing or an action already has elsewhere, never a text symbol or an emoji.

### Icon Buttons

A button showing only an icon needs a name for screen readers, which is its tooltip's text. `name_icon_button(button, name)` from `openscientist.webapp_components.components.common` sets both, and `icon_button_template(attributes, name)` writes such a button for a Quasar slot template. Show code with `render_code` from the same module instead of `ui.code`, whose copy button has no name.

### Field Rows

Fields and the buttons acting on them sit in `render_field_row()` from `openscientist.webapp_components.components.common`, with every field `outlined dense`. The row lines its children up with the top of the field boxes and gives its buttons the field height, so the space a field with `validation` keeps for its message never pushes a button down. Never align such a row with `items-end` or `items-center`.

### Page Width

A page takes one of two widths from `render_navigator`, 1280px for lists, job pages and Admin, and 768px with `narrow=True` for forms. It applies through `set_page_width` in `openscientist.webapp_components.components.common` to everything below the header, the error and not found states included, and adds the 16px of padding on each side. Never give a page's outer column, a banner or a tab panel a `max-w-*`, `mx-auto` or `px-*` of its own.

### Page Titles

Every page has exactly one `h1`, which screen readers use to tell what the page is. Render it with `render_page_title(title, visible=True)` from `openscientist.webapp_components.components.common`. Leave `visible` out on a page with tabs, where the open tab names the content and a title above it would only repeat the navigation, so that only screen readers get the title. A page about one item, such as a skill or a dataset, has the item's name as its title.

### Dialog Titles

A dialog needs a name for screen readers, which is its visible title. Render the title with `render_dialog_title(dialog, title)` from `openscientist.webapp_components.components.dialogs` instead of `ui.label`. It returns the label, so style it with `.classes(...)` as usual.

### Reused Dialogs

A dialog that is built once and opened again calls `empty_on_open(dialog, field)` from `openscientist.webapp_components.components.common` for a field that must start empty. Never empty the field while closing the dialog, because the browser then brings the old text back.

### Agent Markdown

Render any markdown written by the agent or an LLM (such as chat replies) with `render_agent_markdown(content)` from `openscientist.webapp_components.components.agent_markdown`, never with a bare `ui.markdown`. It strips scripts, styles, forms and remote images before the content reaches the page, and lowers every heading by one level, since the page has its own `h1`. Other stored markdown, such as a skill's text, lowers its headings with `demote_headings` from the same module.

### Adding New Components

When you need a new UI pattern used in multiple places:
1. Add a reusable function to the fitting module under `src/openscientist/webapp_components/components/`
2. Document it in this section
3. Update existing inline code to use the component

## Key Components

### Authentication (`src/openscientist/auth/`)

- OAuth providers (Google, GitHub, mock for dev)
- Session management with cookies
- `@require_auth` decorator for protected pages

### Providers (`src/openscientist/providers/`)

- `check_provider_config()` - Validates LLM provider setup
- Supports Anthropic, CBORG, Vertex AI, AWS Bedrock, Azure AI Foundry, OpenAI, Azure OpenAI, Ollama, vLLM and llama.cpp

### Web App (`src/openscientist/webapp_components/`)

- NiceGUI-based UI
- Pages in `pages/` subdirectory
- Shared UI components in `ui_components.py`, helpers in `utils/`

## Environment Variables

| Variable               | Required | Description                         |
| ---------------------- | -------- | ----------------------------------- |
| `DATABASE_URL`         | Yes      | PostgreSQL connection string        |
| `ADMIN_DATABASE_URL`   | Yes      | Connection string of the `openscientist_admin` login |
| `OPENSCIENTIST_SECRET_KEY`    | Yes      | Master secret (derives all auth keys)|
| `OPENSCIENTIST_PROVIDER` | Yes    | Provider name (anthropic, cborg, vertex, bedrock, foundry, openai, azure-openai, ollama, vllm, llamacpp). There is no default: an unset value raises at startup. |
| `OPENSCIENTIST_MODEL`  | No       | Model id for the selected provider. |
| `ANTHROPIC_API_KEY`    | Depends  | Required if using Anthropic         |
| `OPENSCIENTIST_MAX_CONCURRENT_JOBS` | No | Max concurrent jobs (default: 1)    |
| `OPENSCIENTIST_MAX_ITERATIONS` | No | Most iterations a job may ask for, seeding the admin setting on first start (default: 20) |
| `OPENSCIENTIST_DEV_MODE`      | No       | Enable dev mode (mock OAuth, etc.)  |

## Related Documentation

- [docs.openscientist.io](https://docs.openscientist.io) - Installation, deployment, air-gapped mode, REST API and architecture
- `docs/SECURITY_REVIEW.md` - Security review, kept current with security changes
