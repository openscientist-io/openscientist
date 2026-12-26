"""Byte counts as the web pages show them."""


def format_size(size_bytes: int) -> str:
    """``size_bytes`` in the largest of B, KB, MB, GB and TB that keeps it at
    least 1, each unit 1024 of the one before, as the upload limit in MB counts."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    size = size_bytes / 1024
    for unit in ("KB", "MB", "GB"):
        if round(size, 1) < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"
