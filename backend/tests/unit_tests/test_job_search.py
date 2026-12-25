from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from agent.app import app

JOB = {
    "id": 1,
    "title": "Engineer",
    "organization": "Example",
    "url": "https://example.org/jobs/1",
    "apply_url": "https://boards.greenhouse.io/example/jobs/42",
    "locations": [{"city": "Austin", "state": "TX"}],
    "description_text": "Work on projects.",
    "salary": {"min": 30, "currency": "USD", "period": "HOUR"},
}


@pytest.fixture
def search(monkeypatch):
    monkeypatch.delenv("JOB_SEARCH_PROVIDER", raising=False)
    monkeypatch.setenv("THEJOBSAPI_KEY", "example")
    monkeypatch.setattr("agent.app._search_query", AsyncMock(return_value="engineer"))
    client = TestClient(app)

    def run(*responses):
        get = AsyncMock(side_effect=responses)
        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        response = client.post(
            "/job-search",
            json={"job_description": "Engineer", "location": "Austin, TX"},
        )
        return response, get

    return run


def test_default_search_still_uses_jsearch(search, monkeypatch):
    monkeypatch.setenv("JSEARCH_API_KEY", "example")
    response, get = search(httpx.Response(200, json={"data": []}))
    assert response.json()["query_used"] == "engineer Austin, TX"
    assert get.call_args.args[0] == "https://jsearch.p.rapidapi.com/search"


def test_demo_never_sends_keys_and_keeps_greenhouse_metadata(search, monkeypatch):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi-demo")
    response, get = search(httpx.Response(200, json={"jobs": [JOB, JOB, {}]}))
    assert get.call_args.args[0].endswith("/v1/demo/jobs")
    assert get.call_args.kwargs["headers"] == {}
    assert get.call_args.kwargs["params"] == {
        "title": "Engineer",
        "city": "Austin, TX",
        "limit": "10",
    }
    [job] = response.json()["jobs"]
    assert job["gh_board_token"] == "example" and job["gh_job_id"] == "42"
    assert job["job_salary_min"] is None and job["job_city"] == "Austin"


@pytest.mark.parametrize("period, ceiling", [("YEAR", 90000), ("WEEK", None)])
def test_only_annual_ceilings_go_in_salary_fields(search, monkeypatch, period, ceiling):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi-demo")
    salary = {
        "min": 0,
        "max": 90000 if period == "YEAR" else 1200,
        "currency": "USD",
        "period": period,
    }
    response, _ = search(httpx.Response(200, json={"jobs": [dict(JOB, salary=salary)]}))
    [job] = response.json()["jobs"]
    assert job["job_salary_min"] is None
    assert job["job_salary_max"] == ceiling


def test_account_follows_empty_pages_and_bounds_results(search, monkeypatch):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi")
    response, get = search(
        httpx.Response(200, json={"jobs": [], "next_cursor": "page2"}),
        httpx.Response(
            200,
            json={
                "jobs": [dict(JOB, id=i) for i in range(1, 13)],
                "next_cursor": "page3",
            },
        ),
    )
    assert len(response.json()["jobs"]) == 10
    assert get.call_count == 2 and get.call_args.args[0].endswith("/v1/jobs")
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer example"}
    assert get.call_args.kwargs["params"]["cursor"] == "page2"
    assert get.call_args.kwargs["params"]["q"] == "engineer"


def test_missing_account_key_does_not_fall_back(search, monkeypatch):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi")
    monkeypatch.delenv("THEJOBSAPI_KEY")
    response, get = search()
    assert response.status_code == 500
    get.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 402, 403, 429, 503])
def test_provider_errors_are_not_retried_or_echoed(search, monkeypatch, status):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi")
    response, get = search(
        httpx.Response(status, text="private", headers={"Retry-After": "12"})
    )
    assert response.status_code == (status if status in {400, 429} else 502)
    assert "private" not in response.text
    if status == 429:
        assert response.headers["retry-after"] == "12"
    get.assert_called_once()


def test_quota_exhaustion_never_retries(search, monkeypatch):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi")
    response, get = search(httpx.Response(429, json={"quota_exceeded": "job"}))
    assert response.status_code == 429 and "allowance" in response.json()["detail"]
    get.assert_called_once()


def test_timeout_does_not_disclose_the_request(search, monkeypatch):
    monkeypatch.setenv("JOB_SEARCH_PROVIDER", "thejobsapi")
    response, get = search(httpx.ReadTimeout("private"))
    assert response.status_code == 504 and "private" not in response.text
    get.assert_called_once()
