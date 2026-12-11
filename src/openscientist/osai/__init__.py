"""OSAI turns a research goal into a plan of runs, each with a role of its own.

The planner runs as a job of kind ``plan`` (``orchestrator/planning.py``) and
stores its plan in ``research_plans``. A run launched from the plan is an
ordinary job that carries its role in ``jobs.brief``.
"""
