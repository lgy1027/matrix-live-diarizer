"""EventBus and SSE /v1/jobs/events regression tests."""
from __future__ import annotations

import asyncio
import json
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.jobs import router as jobs_router
from app.services.event_bus import EventBus


class _FakeJobRepo:
    def list(self, limit: int = 100):
        return [{"id": "job-1", "meeting_id": "m-1", "status": "running", "stage": "transcribing", "progress": 40}]


async def test_event_bus_publishes_and_bounds_slow_subscribers():
    bus = EventBus(max_queue_size=2)
    async with bus.subscribe() as queue:
        bus.publish({"type": "job_update", "progress": 10})
        bus.publish({"type": "job_update", "progress": 20})
        bus.publish({"type": "job_update", "progress": 30})
        first = queue.get_nowait()
        second = queue.get_nowait()
        assert first["progress"] == 20
        assert second["progress"] == 30
        assert queue.empty()


async def test_event_bus_cross_thread_publish():
    bus = EventBus()
    async with bus.subscribe() as queue:
        thread = threading.Thread(
            target=lambda: bus.publish({"type": "job_update", "job_id": "j-thread", "progress": 75})
        )
        thread.start()
        thread.join(timeout=2)
        event = await asyncio.wait_for(queue.get(), timeout=2)
        assert event["job_id"] == "j-thread"
        assert event["progress"] == 75


def test_jobs_sse_endpoint_emits_snapshot_and_updates():
    app = FastAPI()
    app.state.job_repo = _FakeJobRepo()
    app.state.event_bus = None
    app.include_router(jobs_router)

    client = TestClient(app)
    with client.stream("GET", "/v1/jobs/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in response.iter_lines() if line]
    assert lines[0] == "event: snapshot"
    assert lines[1].startswith("data: ")
    payload = json.loads(lines[1][6:])
    assert payload["items"][0]["id"] == "job-1"
