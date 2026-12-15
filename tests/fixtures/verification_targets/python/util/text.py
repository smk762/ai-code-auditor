"""Plain helpers: nothing here is worth a property."""


def title(s: str) -> str:
    words = s.split()
    return " ".join(w.capitalize() for w in words)


def set_status(job, status: str) -> None:
    job.status = status
    job.touched = True
