"""What a job may ask for, whether the website or the REST API creates it."""

MIN_QUESTION_LENGTH = 10
MIN_ITERATIONS = 2
DEFAULT_ITERATIONS = 10


def fewest_iterations(cap: int) -> int:
    return min(MIN_ITERATIONS, cap)


def default_iterations(cap: int) -> int:
    return min(DEFAULT_ITERATIONS, cap)
