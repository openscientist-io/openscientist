"""The words that explain a queued job's wait, shared by the job page and the jobs list."""

from openscientist.admin_settings import hide_cost_amounts
from openscientist.job.queue import QueueStanding

FAIR_SHARE_NOTE = (
    "Users who ran less recently go first, so a newer job from someone else can move ahead."
)


def queue_place_label(standing: QueueStanding) -> str:
    return f"{standing.position} of {standing.length} in line"


def queue_explanation(standing: QueueStanding, show_costs: bool) -> list[str]:
    """Why the job waits, its place in line, the fair-share rule and a rough
    wait when one is honest, one sentence each."""
    slots = f"{standing.busy} of {standing.slots} slots busy"
    if standing.held_by is not None:
        reason = standing.held_by if show_costs else hide_cost_amounts(standing.held_by)
        waiting = f"The queue waits on a budget limit ({slots}). {reason}"
    elif standing.busy >= standing.slots:
        waiting = f"Waiting for a free slot ({slots})."
    else:
        waiting = f"Starting shortly ({slots})."
    lines = [waiting, f"Number {queue_place_label(standing)}.", FAIR_SHARE_NOTE]
    if standing.wait is not None:
        lines.append(f"Recent run times suggest it starts {standing.wait}.")
    return lines
