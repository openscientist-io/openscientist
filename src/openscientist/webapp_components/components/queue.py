"""The words that explain a queued job's wait, shared by the job page and the jobs list."""

from openscientist.admin_settings import hide_cost_amounts
from openscientist.job.queue import QueueStanding

FAIR_SHARE_NOTE = (
    "Users who ran less recently go first, so a newer job from someone else can move ahead."
)


def queue_place_label(standing: QueueStanding) -> str:
    return f"{standing.position} of {standing.length} in line"


def queue_hold(standing: QueueStanding, show_costs: bool) -> str:
    """What the job waits on, in one sentence."""
    if standing.held_by is not None:
        reason = standing.held_by if show_costs else hide_cost_amounts(standing.held_by)
        return f"The queue waits on a budget limit. {reason}"
    if standing.busy >= standing.slots:
        return "Waiting for a free slot."
    return "Starting shortly."


def queue_explanation(standing: QueueStanding, show_costs: bool) -> list[str]:
    """Why the job waits, its place in line, the fair-share rule and a rough
    wait when one is honest, one sentence each."""
    lines = [
        queue_hold(standing, show_costs),
        f"Number {queue_place_label(standing)}, {standing.busy} of {standing.slots} slots busy.",
        FAIR_SHARE_NOTE,
    ]
    if standing.wait is not None:
        lines.append(f"Recent run times suggest it starts {standing.wait.phrase}.")
    return lines
