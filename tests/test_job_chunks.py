import json

from app.repositories.database import Database
from app.repositories.jobs import JobRepository
from app.repositories.meetings import MeetingRepository
from app.services.audio_files import plan_audio_chunks, plan_time_chunks
import numpy as np


def test_job_chunks_are_durable_and_ordered(tmp_path):
    db = Database(str(tmp_path / "chunks.db"))
    db.init_schema()
    meetings = MeetingRepository(db)
    jobs = JobRepository(db)
    meeting_id = meetings.create(
        source="upload", title="长音频", original_filename="long.wav",
        audio_path="long.wav", processing_mode="quick", status="processing",
    )
    job_id = jobs.create(meeting_id)

    assert jobs.initialize_chunks(job_id, [(0, 90), (89, 180)]) == 2
    assert jobs.initialize_chunks(job_id, [(0, 1)]) == 2
    claimed = jobs.claim_chunks(job_id, 2)
    assert [item["chunk_index"] for item in claimed] == [0, 1]
    assert jobs.complete_chunk(job_id, 1, {"text": "后半段"}) is True
    assert jobs.complete_chunk(job_id, 0, {"text": "前半段"}) is True

    chunks = jobs.list_chunks(job_id)
    assert [item["status"] for item in chunks] == ["completed", "completed"]
    assert json.loads(chunks[0]["result_json"])["text"] == "前半段"


def test_running_chunks_reset_after_restart(tmp_path):
    db = Database(str(tmp_path / "chunks-recovery.db"))
    db.init_schema()
    meetings = MeetingRepository(db)
    jobs = JobRepository(db)
    meeting_id = meetings.create(
        source="upload", title="恢复", original_filename="recovery.wav",
        audio_path="recovery.wav", processing_mode="quick", status="processing",
    )
    job_id = jobs.create(meeting_id)
    jobs.initialize_chunks(job_id, [(0, 90)])
    jobs.claim_chunks(job_id, 1)

    assert jobs.reset_running_chunks(job_id) == 1
    assert jobs.list_chunks(job_id)[0]["status"] == "queued"


def test_chunk_plans_cover_audio_with_context_overlap():
    audio = np.zeros(16000 * 205, dtype=np.float32)
    plan = plan_audio_chunks(audio, 16000, 90, 1)
    assert plan[0][0] == 0
    assert plan[-1][1] == 205
    assert all(left < right for left, right in plan)
    assert all(plan[index + 1][0] < plan[index][1] for index in range(len(plan) - 1))
    assert plan_time_chunks(205, 90, 1) == [(0.0, 90.0), (89.0, 179.0), (178.0, 205)]
