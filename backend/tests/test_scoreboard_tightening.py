import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.routes.videos import _resolve_local_media_path
from scripts.ocr_engine import (
    EventDetector,
    ScoreState,
    _step_score_confirmation,
    calculate_clip_ranges,
    parse_score,
    reconcile_chunk_events,
)


class TestParseScoreFormats:
    def test_standard_slash(self):
        s = parse_score("145/3")
        assert s is not None and s.runs == 145 and s.wickets == 3

    def test_dash_and_pipe_separators(self):
        for raw in ("145-3", "145 - 3", "145|3", "145\\3"):
            s = parse_score(raw)
            assert s is not None, f"Failed on {raw}"
            assert (s.runs, s.wickets) == (145, 3)

    def test_embedded_labels_and_overs(self):
        for raw in ("IND 145/3 (18.2)", "SCORE: 145-3*", "145/3 T:180"):
            s = parse_score(raw)
            assert s is not None, f"Failed on {raw}"
            assert (s.runs, s.wickets) == (145, 3)

    def test_australian_wickets_first(self):
        s = parse_score("3/145")
        assert s is not None and s.runs == 145 and s.wickets == 3
        s2 = parse_score("4-128")
        assert s2 is not None and s2.runs == 128 and s2.wickets == 4

    def test_space_separated_and_concatenated(self):
        s1 = parse_score("145 3")
        assert s1 is not None and (s1.runs, s1.wickets) == (145, 3)
        s2 = parse_score("1453", prev_wickets=2)
        assert s2 is not None and (s2.runs, s2.wickets) == (145, 3)


class TestEventDetectorTightening:
    def _feed(self, detector: EventDetector, score: ScoreState, start_t: float, count: int = 3):
        events = []
        for i in range(count):
            ev = detector.detect(score, start_t + i)
            if ev:
                events.append(ev)
        return events

    def test_rejects_implausible_run_jump_wicket(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        self._feed(det, ScoreState(2, 0), 0.0)
        events = self._feed(det, ScoreState(45, 1), 20.0)
        assert events == []

    def test_blocks_duplicate_wicket_at_same_count(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        self._feed(det, ScoreState(9, 0), 0.0)
        e1 = self._feed(det, ScoreState(9, 1), 20.0)
        assert [e["type"] for e in e1] == ["WICKET"]

        # Runs-only fallback (-1 wickets) must NOT drop wicket count to 0
        e_runs_only = self._feed(det, ScoreState(59, -1), 40.0)
        assert e_runs_only == []
        assert det.last_stable_score is not None
        assert det.last_stable_score.wickets == 1

        # Returning to 59/1 must NOT fire a false 59/0 -> 59/1 wicket
        e2 = self._feed(det, ScoreState(59, 1), 60.0)
        assert e2 == []

    def test_detects_real_four_six_and_wicket_with_accurate_timestamp(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        self._feed(det, ScoreState(10, 0), 0.0)

        e_four = self._feed(det, ScoreState(14, 0), 20.0)
        assert [e["type"] for e in e_four] == ["FOUR"]
        # Timestamp must mark start of score change (20.0s), not confirmation lag (22.0s)
        assert e_four[0]["timestamp"] == 20.0

        e_six = self._feed(det, ScoreState(20, 0), 40.0)
        assert [e["type"] for e in e_six] == ["SIX"]

        e_wicket = self._feed(det, ScoreState(20, 1), 60.0)
        assert [e["type"] for e in e_wicket] == ["WICKET"]

    def test_confirmation_step_resets_on_ocr_failure_and_keeps_steady_on_skip(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        last_valid, cand, cnt = None, None, 0
        # Establish 10/0
        for t in (0.0, 1.0, 2.0, 3.0):
            _, last_valid, cand, cnt, _ = _step_score_confirmation(
                det, ScoreState(10, 0), True, t, None, last_valid, cand, cnt
            )

        # Boundary appears on changed frame (t=20), then frame skipped (t=21, t=22)
        ev, last_valid, cand, cnt, _ = _step_score_confirmation(
            det, ScoreState(14, 0), True, 20.0, None, last_valid, cand, cnt
        )
        assert ev is None
        ev, last_valid, cand, cnt, _ = _step_score_confirmation(
            det, None, False, 21.0, None, last_valid, cand, cnt
        )
        ev2, last_valid, cand, cnt, _ = _step_score_confirmation(
            det, None, False, 22.0, None, last_valid, cand, cnt
        )
        fired = [e for e in (ev, ev2) if e]
        assert len(fired) == 1 and fired[0]["type"] == "FOUR"

        # Active OCR failure (should_run_ocr=True, score=None) resets candidate state
        _, last_valid, cand, cnt, _ = _step_score_confirmation(
            det, None, True, 30.0, None, last_valid, cand, cnt
        )
        assert cand is None and cnt == 0


class TestCrossChunkReconciliationAndClips:
    def test_reconcile_prunes_false_chunk_resets_and_duplicate_wickets(self):
        raw_events = [
            {"type": "FOUR", "timestamp": 4700.0, "score_before": "5/0", "score_after": "9/0"},
            {"type": "WICKET", "timestamp": 4767.0, "score_before": "9/0", "score_after": "9/1"},
            {"type": "WICKET", "timestamp": 4827.0, "score_before": "9/0", "score_after": "9/1"},
            {"type": "WICKET", "timestamp": 4931.0, "score_before": "1/0", "score_after": "1/1"},
            {"type": "WICKET", "timestamp": 5103.0, "score_before": "213/0", "score_after": "213/1"},
            {"type": "WICKET", "timestamp": 5667.0, "score_before": "1/0", "score_after": "1/1"},
            {"type": "FOUR", "timestamp": 6197.0, "score_before": "55/1", "score_after": "59/1"},
            {"type": "WICKET", "timestamp": 6235.0, "score_before": "59/0", "score_after": "59/1"},
            {"type": "FOUR", "timestamp": 7015.0, "score_before": "67/3", "score_after": "71/3"},
            {"type": "WICKET", "timestamp": 7422.0, "score_before": "77/3", "score_after": "77/4"},
        ]
        cleaned = reconcile_chunk_events(raw_events)
        wickets = [e for e in cleaned if e["type"] == "WICKET"]
        assert [(e["score_before"], e["score_after"]) for e in wickets] == [
            ("9/0", "9/1"),
            ("77/3", "77/4"),
        ]
        assert len([e for e in cleaned if e["type"] == "FOUR"]) == 3

    def test_reconcile_preserves_genuine_second_innings(self):
        raw_events = [
            {"type": "FOUR", "timestamp": 100.0, "score_before": "150/4", "score_after": "154/4"},
            {"type": "WICKET", "timestamp": 200.0, "score_before": "154/4", "score_after": "154/5"},
            {"type": "FOUR", "timestamp": 1200.0, "score_before": "2/0", "score_after": "6/0"},
            {"type": "WICKET", "timestamp": 1400.0, "score_before": "14/0", "score_after": "14/1"},
        ]
        cleaned = reconcile_chunk_events(raw_events)
        assert len(cleaned) == 4

    def test_reconcile_prunes_upward_ocr_outlier_even_on_first_wicket(self):
        raw_events = [
            {"type": "FOUR", "timestamp": 100.0, "score_before": "5/0", "score_after": "9/0"},
            {"type": "WICKET", "timestamp": 200.0, "score_before": "213/0", "score_after": "213/1"},
            {"type": "FOUR", "timestamp": 300.0, "score_before": "12/0", "score_after": "16/0"},
        ]
        cleaned = reconcile_chunk_events(raw_events)
        assert [e["score_after"] for e in cleaned] == ["9/0", "16/0"]

    def test_clip_ranges_respect_custom_padding(self):
        events = [{"type": "FOUR", "timestamp": 100.0}]
        ranges_3 = calculate_clip_ranges(events, video_duration=500.0, padding_before=3.0, padding_after=3.0)
        assert (ranges_3[0]["start"], ranges_3[0]["end"]) == (97.0, 103.0)

        ranges_12 = calculate_clip_ranges(events, video_duration=500.0, padding_before=12.0, padding_after=8.0)
        assert (ranges_12[0]["start"], ranges_12[0]["end"]) == (88.0, 108.0)

    def test_resolve_local_media_path_maps_static_highlights(self):
        resolved = _resolve_local_media_path("/static/highlights/abc_highlights.mp4")
        assert resolved == Path("storage/highlight/abc_highlights.mp4")

    def test_supercut_download_endpoint_serves_attachment(self):
        import uuid
        from fastapi.testclient import TestClient
        from main import app
        from database.config import SessionLocal
        from database.models.user import User
        from database.models.video import Video, HighlightJob, VideoStatus, VideoVisibility

        test_id = str(uuid.uuid4())
        rel_highlight = Path("storage/highlight") / f"{test_id}_highlights.mp4"
        rel_highlight.parent.mkdir(parents=True, exist_ok=True)
        rel_highlight.write_bytes(b"fake-mp4-bytes")

        db = SessionLocal()
        try:
            owner = db.query(User).first()
            assert owner is not None
            video = Video(
                id=test_id,
                title="Test Match Highlights",
                file_path=f"/static/highlights/{test_id}_highlights.mp4",
                visibility=VideoVisibility.PUBLIC.value,
                uploaded_by=owner.id,
                status=VideoStatus.COMPLETED.value,
            )
            job = HighlightJob(
                video_id=test_id,
                status=VideoStatus.COMPLETED.value,
                supercut_path=f"/static/highlights/{test_id}_highlights.mp4",
            )
            db.add(video)
            db.add(job)
            db.commit()

            client = TestClient(app)
            resp = client.get(f"/api/v1/videos/{test_id}/supercut?kind=highlights&download=true")
            assert resp.status_code == 200
            assert "attachment" in resp.headers.get("content-disposition", "")
            assert resp.content == b"fake-mp4-bytes"
        finally:
            db.query(HighlightJob).filter(HighlightJob.video_id == test_id).delete()
            db.query(Video).filter(Video.id == test_id).delete()
            db.commit()
            db.close()
            rel_highlight.unlink(missing_ok=True)


class TestJobCancelAndDelete:
    def test_cancel_processing_job_and_delete_video(self):
        import uuid
        from fastapi.testclient import TestClient
        from main import app
        from database.config import SessionLocal
        from database.models.user import User
        from database.models.video import Video, HighlightJob, VideoStatus, VideoVisibility
        from services.ocr_task import is_job_cancelled, register_job_cancel_event, unregister_job
        from utils.auth import create_access_token

        test_id = str(uuid.uuid4())
        raw_upload = Path("storage/uploads") / f"{test_id}.mp4"
        raw_upload.parent.mkdir(parents=True, exist_ok=True)
        raw_upload.write_bytes(b"raw-video-bytes")

        db = SessionLocal()
        try:
            admin = db.query(User).filter(User.role == "ADMIN").first() or db.query(User).first()
            assert admin is not None
            token = create_access_token(data={"sub": admin.email, "role": admin.role})

            video = Video(
                id=test_id,
                title="Cancelable Match",
                file_path=str(raw_upload),
                visibility=VideoVisibility.PUBLIC.value,
                uploaded_by=admin.id,
                status=VideoStatus.PROCESSING.value,
            )
            job = HighlightJob(
                video_id=test_id,
                status=VideoStatus.PROCESSING.value,
                progress_percent=25,
            )
            db.add(video)
            db.add(job)
            db.commit()

            register_job_cancel_event(test_id)
            client = TestClient(app)
            headers = {"Authorization": f"Bearer {token}"}

            active_resp = client.get("/api/v1/jobs/active", headers=headers)
            assert active_resp.status_code == 200
            assert any(j["video_id"] == test_id for j in active_resp.json()["jobs"])

            cancel_resp = client.post(
                f"/api/v1/jobs/{test_id}/cancel?delete_video=true",
                headers=headers,
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["status"] == "cancelled"
            assert is_job_cancelled(test_id) is True
            assert not raw_upload.exists()

            db.expire_all()
            updated_video = db.query(Video).filter(Video.id == test_id).first()
            assert updated_video is not None and updated_video.deleted_at is not None
        finally:
            unregister_job(test_id)
            db.query(HighlightJob).filter(HighlightJob.video_id == test_id).delete()
            db.query(Video).filter(Video.id == test_id).delete()
            db.commit()
            db.close()
            raw_upload.unlink(missing_ok=True)

    def test_delete_video_cancels_active_job_and_cleans_files(self):
        import uuid
        from fastapi.testclient import TestClient
        from main import app
        from database.config import SessionLocal
        from database.models.user import User
        from database.models.video import Video, HighlightJob, VideoStatus, VideoVisibility
        from services.ocr_task import is_job_cancelled, register_job_cancel_event, unregister_job
        from utils.auth import create_access_token

        test_id = str(uuid.uuid4())
        reel_file = Path("storage/highlight") / f"{test_id}_highlights.mp4"
        reel_file.parent.mkdir(parents=True, exist_ok=True)
        reel_file.write_bytes(b"reel-bytes")

        db = SessionLocal()
        try:
            admin = db.query(User).filter(User.role == "ADMIN").first() or db.query(User).first()
            assert admin is not None
            token = create_access_token(data={"sub": admin.email, "role": admin.role})

            video = Video(
                id=test_id,
                title="Deletable Match",
                file_path=f"/static/highlights/{test_id}_highlights.mp4",
                visibility=VideoVisibility.PUBLIC.value,
                uploaded_by=admin.id,
                status=VideoStatus.PROCESSING.value,
            )
            job = HighlightJob(
                video_id=test_id,
                status=VideoStatus.PROCESSING.value,
            )
            db.add(video)
            db.add(job)
            db.commit()

            register_job_cancel_event(test_id)
            client = TestClient(app)
            headers = {"Authorization": f"Bearer {token}"}

            del_resp = client.delete(f"/api/v1/videos/{test_id}", headers=headers)
            assert del_resp.status_code == 204
            assert is_job_cancelled(test_id) is True
            assert not reel_file.exists()
        finally:
            unregister_job(test_id)
            db.query(HighlightJob).filter(HighlightJob.video_id == test_id).delete()
            db.query(Video).filter(Video.id == test_id).delete()
            db.commit()
            db.close()
            reel_file.unlink(missing_ok=True)

    def test_local_resumable_options_and_chunked_put(self):
        import uuid
        from fastapi.testclient import TestClient
        from main import app

        blob_name = f"raw_matches/{uuid.uuid4().hex[:8]}_test.mp4"
        dest = Path("storage/uploads") / blob_name
        client = TestClient(app)
        try:
            opt = client.options(f"/api/v1/storage/local-resumable/{blob_name}")
            assert opt.status_code == 200

            r1 = client.put(
                f"/api/v1/storage/local-resumable/{blob_name}",
                content=b"hello",
                headers={"Content-Range": "bytes 0-4/10"},
            )
            assert r1.status_code == 308
            assert r1.headers.get("range") == "bytes=0-4"

            probe = client.put(
                f"/api/v1/storage/local-resumable/{blob_name}",
                headers={"Content-Range": "bytes */10"},
            )
            assert probe.status_code == 308
            assert probe.headers.get("range") == "bytes=0-4"

            r2 = client.put(
                f"/api/v1/storage/local-resumable/{blob_name}",
                content=b"world",
                headers={"Content-Range": "bytes 5-9/10"},
            )
            assert r2.status_code == 200
            assert dest.read_bytes() == b"helloworld"
        finally:
            dest.unlink(missing_ok=True)
