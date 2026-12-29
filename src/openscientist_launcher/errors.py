"""The failures the API answers, each with a status and a stable code."""

from __future__ import annotations

NOT_FOUND_MESSAGE = "container not found"


class ApiError(Exception):
    """A failure the API answers with a status, a stable code and a message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def not_found() -> ApiError:
    """The uniform answer for a missing container and a foreign one alike."""
    return ApiError(404, "not_found", NOT_FOUND_MESSAGE)


def bad_request(detail: str) -> ApiError:
    return ApiError(400, "bad_request", detail)


def image_missing(image: str) -> ApiError:
    return ApiError(409, "image_missing", f"image {image} is not available")


def runtime_error(exc: BaseException) -> ApiError:
    """The container runtime answered, but the operation failed."""
    return ApiError(502, "runtime_error", str(exc))


def dataset_source_unavailable(exc: OSError) -> ApiError:
    return ApiError(503, "dataset_source_unavailable", f"cannot read the dataset source: {exc}")


def storage_reserve(message: str) -> ApiError:
    return ApiError(507, "storage_reserve", message)


def catalog_unavailable() -> ApiError:
    return ApiError(409, "catalog_unavailable", "this launcher cannot download catalog entries")


def download_conflict(message: str) -> ApiError:
    return ApiError(409, "download_conflict", message)


def download_space(message: str) -> ApiError:
    return ApiError(507, "download_space", message)
