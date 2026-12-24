"""The words that explain a queued job's wait, shared by the job page and the jobs list."""

from openscientist.admin_settings import hide_cost_amounts
from openscientist.job.queue import QueueStanding

FAIR_SHARE_NOTE = (
    "Users who ran less recently go first, so a newer job from someone else can move ahead."
)


def queue_hold(standing: QueueStanding, show_costs: bool) -> str:
    """What the job waits on, in one sentence."""
    if standing.slots == 0:
        return "No job slots are configured."
    if standing.held_by is not None:
        if standing.position > 1 and not standing.held_by.startswith(
            ("Project monthly spend limit of $", "Project 24-hour spend limit of $")
        ):
            return "The queue waits on a budget limit."
        reason = standing.held_by if show_costs else hide_cost_amounts(standing.held_by)
        return f"The queue waits on a budget limit. {reason}"
    if standing.busy >= standing.slots:
        return "Waiting for a free slot."
    if standing.position > standing.slots - standing.busy:
        return "Other jobs are ahead in the queue."
    return "Starting shortly."


def queue_explanation(standing: QueueStanding, show_costs: bool) -> list[str]:
    """Why the job waits, the busy slots, the fair-share rule and a rough wait
    when one is honest, one sentence each. A job's place in line is left out,
    since a job moving ahead would show as the job falling back."""
    lines = [
        queue_hold(standing, show_costs),
        f"{standing.busy} of {standing.slots} slots busy.",
        FAIR_SHARE_NOTE,
    ]
    if standing.wait is not None:
        lines.append(f"Recent run times suggest it starts {standing.wait.phrase}.")
    return lines
