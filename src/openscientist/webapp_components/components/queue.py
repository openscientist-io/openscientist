"""The words that explain a queued job's wait, shared by the job page and the jobs list."""

from openscientist.admin_settings import hide_cost_amounts
from openscientist.job.queue import QueueStanding

FAIR_SHARE_NOTE = (
    "Users who ran less recently go first, so a newer job from someone else can move ahead."
)


def _round_half_up(count: int, step: int) -> int:
    return (count + step // 2) // step * step


def jobs_ahead(position: int) -> tuple[str, str]:
    """The jobs ahead of 1-based ``position`` as a count and its caption,
    exact up to five and rounded beyond, so a job moving ahead of a long line
    goes unnoticed."""
    ahead = position - 1
    if ahead == 0:
        return "Next", "in line"
    if ahead == 1:
        return "1", "job ahead"
    if ahead <= 5:
        return str(ahead), "jobs ahead"
    return f"about {_round_half_up(ahead, 5 if ahead <= 20 else 10)}", "jobs ahead"


def queue_place_label(standing: QueueStanding) -> str:
    return " ".join(jobs_ahead(standing.position))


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
        f"{queue_place_label(standing).capitalize()}, "
        f"{standing.busy} of {standing.slots} slots busy.",
        FAIR_SHARE_NOTE,
    ]
    if standing.wait is not None:
        lines.append(f"Recent run times suggest it starts {standing.wait.phrase}.")
    return lines
