import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.routes.videos import _resolve_local_media_path
from scripts.ocr_engine import (
    EventDetector,
    MERGE_GAP_THRESHOLD,
    PADDING_AFTER,
    PADDING_BEFORE,
    ScoreState,
    _extract_clip_segment,
    _step_score_confirmation,
    calculate_clip_ranges,
    create_supercut,
    get_video_duration,
    parse_score,
    reconcile_chunk_events,
    recover_cross_chunk_wickets,
    remove_duplicate_events,
)
from services.ocr_task import normalize_ocr_job_config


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


class TestTrimPaddingAndSmoothClips:
    def test_default_padding_and_trim_clamping(self):
        assert PADDING_BEFORE == 10.0
        assert PADDING_AFTER == 5.0
        assert MERGE_GAP_THRESHOLD == 4.0

        events = [
            {"type": "FOUR", "timestamp": 1804.0},
            {"type": "SIX", "timestamp": 2398.0},
        ]
        ranges = calculate_clip_ranges(
            events,
            video_duration=3600.0,
            min_time=1800.0,
            max_time=2400.0,
        )
        assert len(ranges) == 2
        assert (ranges[0]["start"], ranges[0]["end"]) == (1800.0, 1809.0)
        assert (ranges[1]["start"], ranges[1]["end"]) == (2388.0, 2400.0)

    def test_normalize_ocr_job_config_validation_and_clamping(self):
        import pytest

        cfg = normalize_ocr_job_config({"start_time": 10, "end_time": 900}, duration_seconds=600)
        assert cfg["start_time"] == 10.0
        assert cfg["end_time"] == 600.0
        assert cfg["padding_before"] == 10.0
        assert cfg["padding_after"] == 5.0

        with pytest.raises(ValueError, match="end_time must be greater"):
            normalize_ocr_job_config({"start_time": 120, "end_time": 120})

        with pytest.raises(ValueError, match="exceeds video duration"):
            normalize_ocr_job_config({"start_time": 700, "end_time": 800}, duration_seconds=600)

    def test_start_processing_accepts_trim_and_padding_options(self, monkeypatch):
        import uuid
        from fastapi.testclient import TestClient
        from main import app
        from database.config import SessionLocal
        from database.models.submission import SubmissionStatus, VideoSubmission
        from database.models.user import User
        from database.models.video import HighlightJob, Video
        from utils.auth import create_access_token
        import api.routes.storage as storage_route

        sub_id = str(uuid.uuid4())
        blob_name = f"raw_matches/{uuid.uuid4().hex[:8]}_trim_test.mp4"
        dest = Path("storage/uploads") / blob_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-video")

        captured = {}

        def _fake_fallback(submission_id: str, ocr_config=None):
            captured["submission_id"] = submission_id
            captured["ocr_config"] = ocr_config

        monkeypatch.setattr(storage_route, "_process_submission_ocr_fallback", _fake_fallback)

        db = SessionLocal()
        vid_id = None
        try:
            owner = db.query(User).filter(User.role == "ADMIN").first() or db.query(User).first()
            assert owner is not None
            token = create_access_token(data={"sub": owner.email, "role": owner.role})

            sub = VideoSubmission(
                id=sub_id,
                player_id=owner.id,
                coach_id=owner.id,
                original_filename="trim_test.mp4",
                video_url=blob_name,
                analysis_type="FULL_MATCH",
                status=SubmissionStatus.PENDING,
            )
            db.add(sub)
            db.commit()

            client = TestClient(app)
            headers = {"Authorization": f"Bearer {token}"}

            bad = client.post(
                f"/api/v1/storage/start-processing?submission_id={sub_id}",
                json={"start_time": 300, "end_time": 100},
                headers=headers,
            )
            assert bad.status_code == 422

            ok = client.post(
                f"/api/v1/storage/start-processing?submission_id={sub_id}",
                json={
                    "start_time": 1800,
                    "end_time": 2400,
                    "padding_before": 9,
                    "padding_after": 4,
                },
                headers=headers,
            )
            assert ok.status_code == 200
            assert captured["submission_id"] == sub_id
            assert captured["ocr_config"]["start_time"] == 1800.0
            assert captured["ocr_config"]["end_time"] == 2400.0
            assert captured["ocr_config"]["padding_before"] == 9.0
            assert captured["ocr_config"]["padding_after"] == 4.0

            video = db.query(Video).filter(Video.file_path == blob_name).first()
            assert video is not None
            vid_id = video.id
            job = db.query(HighlightJob).filter(HighlightJob.video_id == vid_id).first()
            assert job is not None
            assert job.config["start_time"] == 1800.0
            assert job.config["padding_before"] == 9.0
            assert job.config["padding_after"] == 4.0
        finally:
            if vid_id:
                db.query(HighlightJob).filter(HighlightJob.video_id == vid_id).delete()
                db.query(Video).filter(Video.id == vid_id).delete()
            db.query(VideoSubmission).filter(VideoSubmission.id == sub_id).delete()
            db.commit()
            db.close()
            dest.unlink(missing_ok=True)

    def test_smooth_faded_clips_and_supercut_concat(self):
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "match.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=12:size=320x180:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-y", str(src),
                ],
                check=True,
            )
            c1 = Path(td) / "c1.mp4"
            c2 = Path(td) / "c2.mp4"
            ok1, err1 = _extract_clip_segment(str(src), 1.0, 3.0, str(c1), has_audio=True)
            ok2, err2 = _extract_clip_segment(str(src), 7.0, 3.0, str(c2), has_audio=True)
            assert ok1 and not err1
            assert ok2 and not err2

            supercut = Path(td) / "supercut.mp4"
            out = create_supercut([str(c1), str(c2)], str(supercut))
            assert out is not None and supercut.exists()
            dur = get_video_duration(str(supercut))
            assert 4.6 <= dur <= 5.3


class TestAdvancedWicketAndBoundaryAccuracy:
    def test_parse_score_ignores_hanging_dash_noise_and_repairs_split_slashes(self):
        assert parse_score("2- 91/7") == ScoreState(91, 7)
        assert parse_score(".1- 128/9") == ScoreState(128, 9)
        assert parse_score("94/ /7") == ScoreState(94, 7)
        assert parse_score("/7 92/") == ScoreState(92, 7)
        assert parse_score("2/7 92/", prev_wickets=7) == ScoreState(92, 7)
        assert parse_score("108/ 3/8") == ScoreState(108, 8)
        assert parse_score("124/ 4/9") == ScoreState(124, 9)

    def test_detector_ignores_stale_overs_and_runs_only_replay_badges(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        for t in (0.0, 1.0, 2.0):
            det.detect(ScoreState(91, 6), t, overs=(25, 3))

        # Stray '4' replay badge (wickets == -1) must not poison or trigger reset
        for t in (95.0, 160.0, 161.0):
            assert det.detect(ScoreState(4, -1), t) is None
        assert det.last_stable_score == ScoreState(91, 6)

        # Wicket arrives while overs counter still reads (25, 3) (score updates before overs graphic)
        fired = []
        for t in (255.0, 256.0, 257.0):
            ev = det.detect(ScoreState(91, 7), t, overs=(25, 3))
            if ev:
                fired.append(ev)
        assert len(fired) == 1
        assert fired[0]["type"] == "WICKET"
        assert fired[0]["timestamp"] == 255.0

    def test_frame_change_detector_catches_equal_histogram_spatial_shift(self):
        import numpy as np
        from scripts.ocr_engine import FrameChangeDetector

        det = FrameChangeDetector()
        img1 = np.zeros((60, 150), dtype=np.uint8)
        img1[15:35, 20:40] = 255

        # Identical image -> skipped
        assert det.has_changed(img1) is True
        assert det.has_changed(img1.copy()) is False

        # Identical pixel count / histogram, shifted position -> caught immediately!
        img2 = np.zeros((60, 150), dtype=np.uint8)
        img2[15:35, 90:110] = 255
        assert det.has_changed(img2) is True

    def test_confirmation_preserves_pre_celebration_wicket_timestamp_across_gap(self):
        det = EventDetector(cooldown_seconds=10.0, history_size=3)
        last_valid, cand, cnt = None, None, 0
        for t in (0.0, 1.0, 2.0, 3.0):
            _, last_valid, cand, cnt, _ = _step_score_confirmation(
                det, ScoreState(91, 6), True, t, None, last_valid, cand, cnt
            )

        # Score changes to 91/7 for 1s at t=255, then hides behind celebration graphic (<empty>) for 15s
        _, last_valid, cand, cnt, _ = _step_score_confirmation(
            det, ScoreState(91, 7), True, 255.0, None, last_valid, cand, cnt
        )
        for t in (256.0, 260.0, 265.0):
            _, last_valid, cand, cnt, _ = _step_score_confirmation(
                det, None, True, t, None, last_valid, cand, cnt
            )

        fired = []
        for t in (271.0, 272.0, 273.0):
            ev, last_valid, cand, cnt, _ = _step_score_confirmation(
                det, ScoreState(91, 7), True, t, None, last_valid, cand, cnt
            )
            if ev:
                fired.append(ev)
        assert len(fired) == 1
        assert fired[0]["type"] == "WICKET"
        assert fired[0]["timestamp"] == 255.0

    def test_wicket_detected_across_minor_negative_wobble_and_missed_runs_gap(self):
        # Case A: slight negative OCR run wobble (125/2 -> 124/3) must still fire WICKET
        det_wobble = EventDetector(cooldown_seconds=10.0, history_size=3)
        for t in (0.0, 1.0, 2.0):
            det_wobble.detect(ScoreState(125, 2), t)
        wobble_events = [
            ev for t in (20.0, 21.0, 22.0)
            if (ev := det_wobble.detect(ScoreState(124, 3), t)) is not None
        ]
        assert len(wobble_events) == 1
        assert wobble_events[0]["type"] == "WICKET"
        assert wobble_events[0]["score_after"] == "124/3"

        # Case B: missed-overs run gap within MAX_WICKET_GAP_RUNS (115/2 -> 124/3, +9 runs) fires WICKET
        det_gap = EventDetector(cooldown_seconds=10.0, history_size=3)
        for t in (0.0, 1.0, 2.0):
            det_gap.detect(ScoreState(115, 2), t)
        gap_events = [
            ev for t in (200.0, 201.0, 202.0)
            if (ev := det_gap.detect(ScoreState(124, 3), t)) is not None
        ]
        assert len(gap_events) == 1
        assert gap_events[0]["type"] == "WICKET"
        assert gap_events[0]["score_after"] == "124/3"

        # Case C: brief 1-run scorer/OCR bump (123/2 -> 122/2) settles within 3s so the
        # subsequent wicket (122/2 -> 122/3 at t=73) keeps exact timestamp and score_before
        det_corr = EventDetector(cooldown_seconds=10.0, history_size=3)
        for t in (38.0, 39.0, 40.0):
            det_corr.detect(ScoreState(123, 2), t)
        for t in range(42, 49):
            assert det_corr.detect(ScoreState(122, 2), float(t)) is None
        corr_wickets = [
            ev for t in (73.0, 74.0, 75.0)
            if (ev := det_corr.detect(ScoreState(122, 3), t)) is not None
        ]
        assert len(corr_wickets) == 1
        assert corr_wickets[0]["type"] == "WICKET"
        assert corr_wickets[0]["score_before"] == "122/2"
        assert corr_wickets[0]["score_after"] == "122/3"
        assert corr_wickets[0]["timestamp"] == 73.0

        # Case D: fast 2-second 10th wicket (138/9 -> 138/10) before scoreboard hides
        det_10 = EventDetector(cooldown_seconds=10.0, history_size=3)
        last_valid, cand, cnt = None, None, 0
        for t in (0.0, 1.0, 2.0, 3.0):
            _, last_valid, cand, cnt, _ = _step_score_confirmation(
                det_10, ScoreState(138, 9), True, t, None, last_valid, cand, cnt
            )
        ev1, last_valid, cand, cnt, _ = _step_score_confirmation(
            det_10, ScoreState(138, 10), True, 20.0, None, last_valid, cand, cnt
        )
        ev2, last_valid, cand, cnt, _ = _step_score_confirmation(
            det_10, ScoreState(138, 10), True, 21.0, None, last_valid, cand, cnt
        )
        assert ev1 is None
        assert ev2 is not None and ev2["type"] == "WICKET" and ev2["score_after"] == "138/10"
        assert ev2["timestamp"] == 20.0

        # Case E: runs-only all-out readout (138/9 -> '138' without '/10', as on NVPlay)
        det_allout = EventDetector(cooldown_seconds=10.0, history_size=3)
        last_valid, cand, cnt = None, None, 0
        for t in (0.0, 1.0, 2.0, 3.0):
            _, last_valid, cand, cnt, _ = _step_score_confirmation(
                det_allout, ScoreState(138, 9), True, t, None, last_valid, cand, cnt
            )
        ev_a1, last_valid, cand, cnt, _ = _step_score_confirmation(
            det_allout, ScoreState(138, -1), True, 82.0, None, last_valid, cand, cnt
        )
        ev_a2, last_valid, cand, cnt, _ = _step_score_confirmation(
            det_allout, ScoreState(138, -1), True, 82.4, None, last_valid, cand, cnt
        )
        assert ev_a1 is None
        assert ev_a2 is not None and ev_a2["type"] == "WICKET" and ev_a2["score_after"] == "138/10"
        assert ev_a2["timestamp"] == 82.0

        # Stray single-digit '4' replay badge at 9 wickets must NOT promote to all-out
        assert det_allout.coerce_all_out_score(ScoreState(4, -1)) == ScoreState(4, -1)

    def test_recover_cross_chunk_wickets_recovers_missing_and_skips_duplicates(self):
        chunk_stats = [
            {
                "chunk_id": 172,
                "first_stable_score": ScoreState(115, 2),
                "first_stable_time": 20645.0,
                "last_stable_score": ScoreState(119, 2),
                "last_stable_time": 20780.0,
            },
            {
                "chunk_id": 173,
                "first_stable_score": ScoreState(124, 3),
                "first_stable_time": 20840.0,
                "last_stable_score": ScoreState(128, 3),
                "last_stable_time": 21160.0,
            },
        ]
        existing = [
            {"type": "FOUR", "timestamp": 20273.0, "score_before": "115/2", "score_after": "119/2"},
            {"type": "FOUR", "timestamp": 21160.0, "score_before": "124/3", "score_after": "128/3"},
        ]
        recovered = recover_cross_chunk_wickets(existing, chunk_stats)
        wickets = [e for e in recovered if e["type"] == "WICKET"]
        assert len(wickets) == 1
        assert wickets[0]["score_before"] == "119/2"
        assert wickets[0]["score_after"] == "124/3"
        assert wickets[0]["timestamp"] == 20835.0

        # If the wicket was already detected by one of the chunks, do NOT duplicate it
        with_existing_wicket = [
            *existing,
            {"type": "WICKET", "timestamp": 20832.0, "score_before": "124/2", "score_after": "124/3"},
        ]
        no_dup = recover_cross_chunk_wickets(with_existing_wicket, chunk_stats)
        assert len([e for e in no_dup if e["type"] == "WICKET"]) == 1

    def test_remove_duplicate_events_keeps_distinct_back_to_back_boundaries_and_dedups_overlap(self):
        events = [
            {"type": "FOUR", "timestamp": 100.0, "score_before": "51/1", "score_after": "55/1"},
            {"type": "FOUR", "timestamp": 103.0, "score_before": "51/1", "score_after": "55/1"},  # chunk overlap dup
            {"type": "FOUR", "timestamp": 120.0, "score_before": "55/1", "score_after": "59/1"},  # next ball 4!
            {"type": "SIX", "timestamp": 145.0, "score_before": "59/1", "score_after": "65/1"},
        ]
        cleaned = remove_duplicate_events(events, time_window=25.0)
        assert [(e["type"], e["score_after"]) for e in cleaned] == [
            ("FOUR", "55/1"),
            ("FOUR", "59/1"),
            ("SIX", "65/1"),
        ]
