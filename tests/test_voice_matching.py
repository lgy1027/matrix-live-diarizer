import numpy as np

from app.services.voice_matcher import classify_person_match, match_person


def sample(
    person_id, vector, model_id="speaker:test:v1:dim=3:norm=l2",
    quality_score=1.0, effective_speech_sec=5.0,
):
    array = np.asarray(vector, dtype=np.float32)
    return {
        "person_id": person_id,
        "embedding": array.tobytes(),
        "model_id": model_id,
        "quality_score": quality_score,
        "effective_speech_sec": effective_speech_sec,
    }


def test_strong_separated_voice_match_is_suggested():
    person_id, score = match_person(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [sample("alice", [0.99, 0.05, 0]), sample("bob", [0, 1, 0])],
        model_id="speaker:test:v1:dim=3:norm=l2",
    )
    assert person_id == "alice"
    assert score > 0.99


def test_weak_or_ambiguous_voice_stays_anonymous():
    assert match_person(
        np.array([1.0, 0.0], dtype=np.float32),
        [sample("alice", [0.7, 0.7], "speaker:test:v1:dim=2:norm=l2")],
        threshold=0.8,
        model_id="speaker:test:v1:dim=2:norm=l2",
    )[0] is None
    assert match_person(
        np.array([1.0, 0.0], dtype=np.float32),
        [
            sample("alice", [1, 0], "speaker:test:v1:dim=2:norm=l2"),
            sample("bob", [0.999, 0.01], "speaker:test:v1:dim=2:norm=l2"),
        ],
        model_id="speaker:test:v1:dim=2:norm=l2",
    )[0] is None


def test_no_compatible_sample_stays_anonymous():
    assert match_person(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [sample("alice", [1.0, 0.0])],
        model_id="speaker:test:v1:dim=3:norm=l2",
    ) == (None, 0.0)


def test_different_embedding_model_is_never_compared():
    assert match_person(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [sample("alice", [1.0, 0.0, 0.0], "speaker:other:v1:dim=3:norm=l2")],
        model_id="speaker:test:v1:dim=3:norm=l2",
    ) == (None, 0.0)
    assert match_person(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [
            sample("alice", [1.0, 0.0, 0.0]),
            sample("bob", [1.0, 0.0, 0.0], "speaker:other:v1:dim=3:norm=l2"),
        ],
    ) == (None, 0.0)


def test_engine_specific_margin_can_reject_close_runner_up():
    samples = [
        sample("alice", [1.0, 0.0], "speaker:test:v1:dim=2:norm=l2"),
        sample("bob", [0.98, 0.2], "speaker:test:v1:dim=2:norm=l2"),
    ]
    assert match_person(
        np.array([1.0, 0.0], dtype=np.float32),
        samples,
        threshold=0.7,
        margin=0.03,
        model_id="speaker:test:v1:dim=2:norm=l2",
    )[0] is None
    assert match_person(
        np.array([1.0, 0.0], dtype=np.float32),
        samples,
        threshold=0.7,
        margin=0.01,
        model_id="speaker:test:v1:dim=2:norm=l2",
    )[0] == "alice"


def test_two_strong_samples_and_enough_speech_are_auto_matched():
    decision = classify_person_match(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [
            sample("alice", [0.999, 0.02, 0]),
            sample("alice", [0.995, -0.03, 0]),
            sample("bob", [0, 1, 0]),
        ],
        model_id="speaker:test:v1:dim=3:norm=l2",
        speech_duration=7.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )

    assert decision.person_id == "alice"
    assert decision.status == "auto_matched"
    assert decision.score > 0.99


def test_single_sample_or_short_speech_stays_a_suggestion():
    common = dict(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        model_id="speaker:test:v1:dim=3:norm=l2",
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )
    one_sample = classify_person_match(
        samples=[sample("alice", [1, 0, 0])], speech_duration=8.0, **common
    )
    short_speech = classify_person_match(
        samples=[sample("alice", [1, 0, 0]), sample("alice", [0.99, 0.01, 0])],
        speech_duration=3.0,
        **common,
    )

    assert one_sample.status == "suggested"
    assert short_speech.status == "suggested"


def test_auto_match_requires_two_independently_strong_samples():
    decision = classify_person_match(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [sample("alice", [1, 0, 0]), sample("alice", [0.5, 0.866, 0])],
        model_id="speaker:test:v1:dim=3:norm=l2",
        speech_duration=8.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )

    assert decision.person_id == "alice"
    assert decision.status == "suggested"


def test_low_quality_enrollment_is_not_enough_for_auto_match():
    decision = classify_person_match(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [
            sample("alice", [1, 0, 0], quality_score=1.0),
            sample("alice", [0.99, 0.01, 0], quality_score=0.2),
        ],
        model_id="speaker:test:v1:dim=3:norm=l2",
        speech_duration=8.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )

    assert decision.status == "suggested"


def test_short_effective_enrollment_is_not_enough_for_auto_match():
    decision = classify_person_match(
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        [
            sample("alice", [1, 0, 0]),
            sample("alice", [0.99, 0.01, 0], effective_speech_sec=1.0),
        ],
        model_id="speaker:test:v1:dim=3:norm=l2",
        speech_duration=8.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )

    assert decision.status == "suggested"


def test_snorm_rescues_borderline_cross_device_candidate():
    model_id = "speaker:test:v1:dim=4:norm=l2"
    samples = [
        sample("alice", [1.0, 0.0, 0.0, 0.0], model_id=model_id),
        sample("bob", [0.0, 1.0, 0.0, 0.0], model_id=model_id),
        sample("carol", [0.0, 0.0, 1.0, 0.0], model_id=model_id),
    ]
    borderline = np.array([0.76, 0.0, 0.0, 0.65], dtype=np.float32)
    borderline = borderline / np.linalg.norm(borderline)
    rescued = classify_person_match(
        borderline,
        samples,
        model_id="speaker:test:v1:dim=4:norm=l2",
        speech_duration=6.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )
    assert rescued.person_id == "alice"
    assert rescued.status == "suggested"

    too_low = np.array([0.50, 0.0, 0.0, 0.86], dtype=np.float32)
    too_low = too_low / np.linalg.norm(too_low)
    rejected = classify_person_match(
        too_low,
        samples,
        model_id="speaker:test:v1:dim=4:norm=l2",
        speech_duration=6.0,
        suggestion_threshold=0.78,
        suggestion_margin=0.03,
        auto_threshold=0.90,
        auto_margin=0.08,
    )
    assert rejected.person_id is None
    assert rejected.status == "anonymous"


def test_multi_engine_embedding_cache_and_reembed_backfill(tmp_path):
    import wave
    from app.repositories.database import Database
    from app.repositories.people import PeopleRepository
    from app.services.voice_sample_reembed import reembed_missing_samples

    db = Database(tmp_path / "test.db")
    repo = PeopleRepository(db)
    person_id = repo.create("Alice")

    wav_path = tmp_path / "alice.wav"
    sr = 16000
    pcm = (np.sin(2 * np.pi * 220 * np.arange(sr * 4) / sr) * 0.25 * 32767).astype("<i2")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    v1 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    repo.add_sample(
        person_id,
        audio_path=str(wav_path),
        duration_sec=4.0,
        embedding=v1.tobytes(),
        embedding_dim=3,
        model_name="speaker:engine_a:v1:dim=3:norm=l2",
        quality_score=0.9,
        effective_speech_sec=3.8,
    )

    class FakeEngineB:
        model_id = "speaker:engine_b:v1:dim=4:norm=l2"
        embedding_dim = 4

        def extract_feat(self, audio):
            return np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32), 4.0

    updated = reembed_missing_samples(repo, FakeEngineB())
    assert updated == 1
    assert len(repo.matching_samples("speaker:engine_a:v1:dim=3:norm=l2", 3)) == 1
    b_matches = repo.matching_samples("speaker:engine_b:v1:dim=4:norm=l2", 4)
    assert len(b_matches) == 1
    assert np.frombuffer(b_matches[0]["embedding"], dtype=np.float32).shape == (4,)
    assert repo.count_strong_samples(person_id, "speaker:engine_b:v1:dim=4:norm=l2") == 1


def test_auto_enroll_confirmed_speaker_adds_clean_meeting_sample(tmp_path, monkeypatch):
    import wave
    from app.config import config
    from app.repositories.database import Database
    from app.repositories.meetings import MeetingRepository
    from app.repositories.people import PeopleRepository
    from app.services.speaker_auto_enroll import auto_enroll_confirmed_speaker

    monkeypatch.setattr(config.storage, "media_dir", str(tmp_path / "media"))
    db = Database(tmp_path / "test.db")
    people_repo = PeopleRepository(db)
    meeting_repo = MeetingRepository(db)

    person_id = people_repo.create("Bob")
    sr = 16000
    t = np.arange(sr * 5) / sr
    sig = (
        0.25 * np.sin(2 * np.pi * 240 * t)
        + 0.15 * np.sin(2 * np.pi * 480 * t)
    )
    pcm = (sig * 32767).astype("<i2")
    wav_path = tmp_path / "meeting.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    meeting_id = meeting_repo.create(source="live", title="M1", audio_path=str(wav_path))
    meeting_repo.replace_generated_transcript(
        meeting_id,
        [{"segment_index": 0, "text": "hello", "start_time": 0.0, "end_time": 4.5, "speaker_label": "SPEAKER_00"}],
    )
    detail = meeting_repo.detail(meeting_id)
    spk_id = detail["speakers"][0]["id"]

    class FakeEngine:
        model_id = "speaker:test:v1:dim=3:norm=l2"
        embedding_dim = 3

        def extract_feat(self, audio):
            return np.array([1.0, 0.0, 0.0], dtype=np.float32), len(audio) / float(sr)

    sample_id = auto_enroll_confirmed_speaker(
        meeting_repo,
        people_repo,
        FakeEngine(),
        meeting_id=meeting_id,
        speaker_id=spk_id,
        person_id=person_id,
    )
    assert sample_id is not None
    assert people_repo.get(person_id)["sample_count"] == 1


def test_in_meeting_cohort_rescues_cross_device_speaker():
    model_id = "speaker:test:v1:dim=4:norm=l2"
    samples = [sample("alice", [1.0, 0.0, 0.0, 0.0], model_id=model_id)]
    # 跨设备场景下本人分数略低于固定阈值 0.55 (0.50)，但显著高于同场另外两位说话人 (0.10, 0.15)
    alice_meeting_vec = np.array([0.50, 0.0, 0.0, 0.866], dtype=np.float32)
    alice_meeting_vec /= np.linalg.norm(alice_meeting_vec)
    other_1 = np.array([0.10, 0.99, 0.0, 0.0], dtype=np.float32)
    other_2 = np.array([0.15, 0.0, 0.98, 0.0], dtype=np.float32)

    rescued = classify_person_match(
        alice_meeting_vec,
        samples,
        model_id=model_id,
        speech_duration=8.0,
        suggestion_threshold=0.55,
        suggestion_margin=0.03,
        auto_threshold=0.68,
        auto_margin=0.06,
        meeting_cohort_vectors=[other_1, other_2],
    )
    assert rescued.person_id == "alice"
    assert rescued.status == "suggested"

    # 若同场其他说话人分数也很接近（无显著区分度），则不强行建议
    close_other = np.array([0.42, 0.90, 0.0, 0.0], dtype=np.float32)
    rejected = classify_person_match(
        alice_meeting_vec,
        samples,
        model_id=model_id,
        speech_duration=8.0,
        suggestion_threshold=0.55,
        suggestion_margin=0.03,
        auto_threshold=0.68,
        auto_margin=0.06,
        meeting_cohort_vectors=[close_other, other_2],
    )
    assert rejected.person_id is None
    assert rejected.status == "anonymous"


def test_auto_enroll_respects_caps_and_guards(tmp_path, monkeypatch):
    from app.config import config
    from app.repositories.database import Database
    from app.repositories.meetings import MeetingRepository
    from app.repositories.people import PeopleRepository
    from app.services.speaker_auto_enroll import (
        AUTO_ENROLL_MAX_TOTAL,
        auto_enroll_confirmed_speaker,
    )

    monkeypatch.setattr(config.storage, "media_dir", str(tmp_path / "media"))
    db = Database(tmp_path / "cap.db")
    pr, mr = PeopleRepository(db), MeetingRepository(db)
    pid = pr.create("Carol")

    assert auto_enroll_confirmed_speaker(mr, pr, object(), meeting_id="m", speaker_id="s", person_id=None) is None

    class FakeEng:
        model_id = "speaker:test:v1:dim=3:norm=l2"
        embedding_dim = 3

        def extract_feat(self, audio):
            return np.array([1.0, 0.0, 0.0], dtype=np.float32), 4.0

    for i in range(AUTO_ENROLL_MAX_TOTAL):
        pr.add_sample(
            pid,
            audio_path=str(tmp_path / f"{i}.wav"),
            duration_sec=4.0,
            embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32).tobytes(),
            embedding_dim=3,
            model_name="speaker:test:v1:dim=3:norm=l2",
            quality_score=0.9,
            effective_speech_sec=3.5,
        )
    assert auto_enroll_confirmed_speaker(mr, pr, FakeEng(), meeting_id="m", speaker_id="s", person_id=pid) is None
