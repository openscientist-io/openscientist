"""
Job management subpackage for OpenScientist.

Module layout:
- types.py — JobStatus, JobInfo, JobStatusUpdateResult
- rules.py — the limits on a new job's question and iterations
- status.py — the guarded status UPDATE both writers of a job's status share
- repository.py — the job table's rows the web process reads and writes
"""

from openscientist.job.types import JobInfo, JobStatus

__all__ = ["JobInfo", "JobStatus"]
