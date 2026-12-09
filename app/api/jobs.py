"""Durable local processing job API."""
import asyncio
import json
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse


router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


@router.get("")
def list_jobs(request: Request, limit: int = Query(100, ge=1, le=200)):
    items = request.app.state.job_repo.list(limit=limit)
    return {"total": len(items), "items": items}


@router.get("/events")
async def stream_job_events(request: Request):
    """Stream real-time job progress updates over Server-Sent Events."""
    bus = getattr(request.app.state, "event_bus", None)

    async def event_stream():
        snapshot = await asyncio.to_thread(request.app.state.job_repo.list, 50)
        yield f"event: snapshot\ndata: {json.dumps({'items': snapshot}, ensure_ascii=False)}\n\n"
        if bus is None:
            return
        async with bus.subscribe() as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: job_update\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{job_id}")
def get_job(job_id: str, request: Request):
    job = request.app.state.job_repo.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    repo = request.app.state.job_repo
    job = repo.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not repo.request_cancel(job_id):
        raise HTTPException(status_code=409, detail="任务已结束,无法取消")
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        updated = repo.get(job_id) or job
        bus.publish(
            {
                "type": "job_update",
                "job_id": job_id,
                "meeting_id": updated.get("meeting_id"),
                "status": updated.get("status"),
                "stage": updated.get("stage"),
                "progress": updated.get("progress", 0),
            }
        )
    return {"message": "已请求取消"}


@router.post("/{job_id}/retry")
def retry_job(job_id: str, request: Request):
    repo = request.app.state.job_repo
    if repo.get(job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not repo.retry(job_id):
        raise HTTPException(status_code=409, detail="只有失败或已取消任务可以重试")
    runner = getattr(request.app.state, "job_runner", None)
    if runner is not None:
        runner.notify()
    updated = repo.get(job_id)
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None and updated is not None:
        bus.publish(
            {
                "type": "job_update",
                "job_id": job_id,
                "meeting_id": updated.get("meeting_id"),
                "status": updated.get("status"),
                "stage": updated.get("stage"),
                "progress": updated.get("progress", 0),
            }
        )
    return updated
