"""The words that explain a queued job's wait, shared by the job page and the jobs list."""

from openscientist.admin_settings import CostView
from openscientist.job.queue import QueueStanding

FAIR_SHARE_NOTE = (
    "Users who ran less recently go first, so a newer job from someone else can move ahead."
)


def queue_hold(standing: QueueStanding, costs: CostView) -> str:
    """What the job waits on, in one sentence."""
    if standing.held_by is not None:
        return f"The queue waits on a budget limit. {costs.redact(standing.held_by)}"
    if standing.busy >= standing.slots:
        return "Waiting for a free slot."
    return "Starting shortly."


def queue_explanation(standing: QueueStanding, costs: CostView) -> list[str]:
    """Why the job waits, the busy slots, the fair-share rule and a rough wait
    when one is honest, one sentence each. A job's place in line is left out,
    since a job moving ahead would show as the job falling back."""
    lines = [
        queue_hold(standing, costs),
        f"{standing.busy} of {standing.slots} slots busy.",
        FAIR_SHARE_NOTE,
    ]
    if standing.wait is not None:
        lines.append(f"Recent run times suggest it starts {standing.wait.phrase}.")
    return lines
