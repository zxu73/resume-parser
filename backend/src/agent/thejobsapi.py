"""US job search using The Jobs API or its shared developer sample."""

from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field, FiniteFloat, HttpUrl, ValidationError


class _Location(BaseModel):
    city: str | None = None
    state: str | None = None


class _Salary(BaseModel):
    currency: str
    period: str
    min: FiniteFloat | None = None
    max: FiniteFloat | None = None


class _Posting(BaseModel):
    id: int = Field(gt=0)
    title: str = Field(min_length=1)
    organization: str = Field(min_length=1)
    country: Literal["US"] = "US"
    status: Literal["active"] = "active"
    url: HttpUrl
    apply_url: HttpUrl | None = None
    locations: list[_Location] = Field(default_factory=list)
    description_text: str | None = None
    salary: _Salary | None = None

    def listing(self) -> dict[str, object]:
        """Use the same fields as JSearch for the endpoint's Greenhouse detection."""
        place = self.locations[0] if self.locations else None
        salary = self.salary
        if salary and (salary.period != "YEAR" or salary.currency != "USD"):
            salary = None
        return {
            "job_id": str(self.id),
            "job_title": self.title,
            "employer_name": self.organization,
            "job_apply_link": str(self.apply_url or self.url),
            "job_city": place.city if place else None,
            "job_state": place.state if place else None,
            "job_description": self.description_text,
            "job_min_salary": salary.min if salary and salary.min else None,
            "job_max_salary": salary.max if salary else None,
        }


async def search(query: str, city: str, *, key: str) -> list[dict[str, object]]:
    """Read at most ten records, following short pages up to three requests."""
    url = "https://api.thejobsapi.com/v1/"
    headers = {}
    if key:
        url += "jobs"
        headers["Authorization"] = f"Bearer {key}"
        params = {"q": query, "country": "US", "description": "text"}
    else:
        url += "demo/jobs"
        params = {"title": query}
    if city:
        params["city"] = city

    jobs: dict[int, dict[str, object]] = {}
    remaining = 10
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for _ in range(3):
                params["limit"] = str(remaining)
                response = await client.get(url, headers=headers, params=params)
                if response.status_code == 429:
                    if "json" in response.headers.get("content-type", ""):
                        problem = response.json()
                        if isinstance(problem, dict) and problem.get("quota_exceeded"):
                            raise HTTPException(429, "Job search allowance exhausted")
                    retry = response.headers.get("Retry-After")
                    raise HTTPException(
                        429,
                        "Job search limit reached",
                        headers={"Retry-After": retry} if retry else None,
                    )
                if response.status_code == 400:
                    raise HTTPException(400, "Check the search text and US city")
                if response.status_code != 200:
                    raise HTTPException(
                        502, f"Job search service error: {response.status_code}"
                    )
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
                    raise HTTPException(502, "Invalid job search response")
                for row in page["jobs"][:remaining]:
                    remaining -= 1
                    try:
                        posting = _Posting.model_validate(row)
                    except ValidationError:
                        continue
                    jobs[posting.id] = posting.listing()
                cursor = page.get("next_cursor")
                if (
                    not remaining
                    or not isinstance(cursor, str)
                    or not cursor
                    or cursor == params.get("cursor")
                ):
                    break
                params["cursor"] = cursor
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "Job search timed out") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise HTTPException(502, "Job search unavailable") from exc
    return list(jobs.values())
