from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class Job:
    platform: str
    company_slug: str
    company_name: str | None
    job_id: str
    title: str
    department: str | None = None
    locations: list[str] = field(default_factory=list)
    is_remote: bool | None = False
    employment_type: str | None = None
    apply_url: str = ""
    posted_at: str | None = None
    description: str | None = None
    scraped_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def dedup_key(job: Job) -> tuple[str, str, str]:
    return (job.platform, job.company_slug, job.job_id)


def dedup(jobs: list[Job]) -> list[Job]:
    seen: dict[tuple[str, str, str], Job] = {}
    for job in jobs:
        seen[dedup_key(job)] = job
    return list(seen.values())
