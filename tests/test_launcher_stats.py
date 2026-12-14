"""The Docker backend's stats, normalised to the launcher's runtime-neutral shape."""

from __future__ import annotations

import pytest

from openscientist_launcher.docker_backend import normalised_stats

_MIB = 1024 * 1024


def test_cpu_share_and_memory_without_cache() -> None:
    stats = normalised_stats(
        {
            "cpu_stats": {
                "cpu_usage": {
                    "total_usage": 200_000_000,
                    "percpu_usage": [100_000_000, 100_000_000],
                },
                "system_cpu_usage": 1_000_000_000,
            },
            "precpu_stats": {
                "cpu_usage": {"total_usage": 100_000_000},
                "system_cpu_usage": 500_000_000,
            },
            "memory_stats": {
                "usage": 200 * _MIB,
                "stats": {"cache": 50 * _MIB},
                "limit": 2048 * _MIB,
            },
        }
    )
    # (100M / 500M) * 2 CPUs * 100
    assert stats["cpu_percent"] == pytest.approx(40.0)
    assert stats["memory_bytes"] == 150 * _MIB
    assert stats["memory_limit_bytes"] == 2048 * _MIB


def test_no_elapsed_system_time_reads_as_idle() -> None:
    stats = normalised_stats(
        {
            "cpu_stats": {
                "cpu_usage": {"total_usage": 100, "percpu_usage": [100]},
                "system_cpu_usage": 500,
            },
            "precpu_stats": {
                "cpu_usage": {"total_usage": 100, "percpu_usage": [100]},
                "system_cpu_usage": 500,
            },
            "memory_stats": {"usage": 0, "stats": {}, "limit": 0},
        }
    )
    assert stats["cpu_percent"] == 0.0


def test_empty_stats_read_as_zero() -> None:
    assert normalised_stats({}) == {"cpu_percent": 0.0, "memory_bytes": 0, "memory_limit_bytes": 0}


def test_online_cpus_count_when_per_cpu_usage_is_missing() -> None:
    stats = normalised_stats(
        {
            "cpu_stats": {
                "cpu_usage": {"total_usage": 200},
                "system_cpu_usage": 1000,
                "online_cpus": 4,
            },
            "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 500},
            "memory_stats": {"usage": 0, "stats": {}, "limit": 0},
        }
    )
    # (100 / 500) * 4 CPUs * 100
    assert stats["cpu_percent"] == pytest.approx(80.0)


def test_cache_above_usage_falls_back_to_usage() -> None:
    stats = normalised_stats(
        {"memory_stats": {"usage": 10 * _MIB, "stats": {"cache": 20 * _MIB}, "limit": 0}}
    )
    assert stats["memory_bytes"] == 10 * _MIB
