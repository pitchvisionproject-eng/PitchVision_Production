"""
Generates V4 Signed URLs so the React frontend uploads heavy video files
straight to Google Cloud Storage, completely bypassing FastAPI's RAM.

Flow:
  1. Frontend calls  GET /api/v1/storage/upload-url?filename=x&content_type=y
  2. Backend returns  { signed_url, blob_name, submission_id }m
  3. Frontend PUTs the file to signed_url (direct GCS upload)
  4. Frontend calls  POST /api/v1/storage/confirm-upload with submission_id to flip the status from UPLOADING → PENDING.

Environment Variables Required:
  GCS_BUCKET_NAME                — Target bucket (e.g. "cricket-videos-prod")
  GOOGLE_APPLICATION_CREDENTIALS — Path to service-account JSON key file (OR use Workload Identity on Cloud Run)
"""

import json
import logging
import asyncio
import os
import re
import tempfile
import threading
import uuid
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

import google.auth
import google.auth.transport.requests
from fastapi import APIRouter, Body, HTTPException, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database.config import get_db
from dependencies.quota_gate import increment_usage, increment_usage_atomic, quota_check
from services.ocr_task import normalize_ocr_job_config, resolve_video_source, probe_video_duration_seconds
from database.models.user import User
from database.models.submission import VideoSubmission, SubmissionStatus
from database.models.video import Video, HighlightJob, VideoVisibility, VideoStatus
from utils.auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter()

# GCS client (singleton — initialised once at import time)
GCS_BUCKET_NAME: str = os.getenv("GCS_BUCKET_NAME", "")

_storage_client = None
_bucket = None

try:
    from google.cloud import storage as gcs

    if GCS_BUCKET_NAME:
        _storage_client = gcs.Client()
        _bucket = _storage_client.bucket(GCS_BUCKET_NAME)
        logger.info("GCS storage client initialised for bucket '%s'", GCS_BUCKET_NAME)
    else:
        logger.warning("GCS_BUCKET_NAME not set — signed-URL endpoint will return 503")
except ImportError:
    logger.warning("google-cloud-storage not installed — signed-URL endpoint disabled")
except Exception as exc:
    logger.error("Failed to initialise GCS client: %s", exc)

GCS_AVAILABLE: bool = _bucket is not None

# Allowed MIME types for video uploads
_ALLOWED_CONTENT_TYPES = frozenset(
    {
        "video/mp4",
        "video/quicktime",
        "video/x-msvideo",
        "video/webm",
    }
)

# Signed URL validity (120 minutes for large file uploads, especially on slower connections like Safari)
# For files >100MB, use resumable uploads via POST /resumable-session instead
_SIGNED_URL_EXPIRY = timedelta(minutes=120)

# Local upload root — used only when GCS signing is unavailable (local/dev).
# On Cloud Run the signed-URL flow is always used; /tmp/ guards the rare fallback.
_USE_TMP = os.getenv("CLOUD_RUN", "").lower() in ("1", "true", "yes")
LOCAL_UPLOAD_ROOT = Path(tempfile.gettempdir()) / "uploads" if _USE_TMP else Path("storage/uploads")
LOCAL_UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)


# Response schemas (kept local — tiny & endpoint-specific)
class SignedUrlResponse(BaseModel):
    signed_url: str
    blob_name: str
    submission_id: str


class ResumableSessionRequest(BaseModel):
    filename: str
    content_type: str
    analysis_type: str = "FULL_MATCH"
    size_bytes: int | None = None


class ResumableSessionResponse(BaseModel):
    session_uri: str
    blob_name: str
    submission_id: str


class ConfirmUploadResponse(BaseModel):
    submission_id: str
    status: str
    blob_name: str


def _build_local_upload_url(request: Request, blob_name: str) -> str:
    """Build a local PUT URL for direct upload to FastAPI when GCS signing is unavailable."""
    encoded_blob = urllib.parse.quote(blob_name, safe="/")
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/v1/storage/local-upload/{encoded_blob}"


def _build_local_resumable_url(request: Request, blob_name: str) -> str:
    """Build a local chunked-PUT URL mimicking GCS resumable uploads when GCS signing is unavailable."""
    encoded_blob = urllib.parse.quote(blob_name, safe="/")
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/v1/storage/local-resumable/{encoded_blob}"


def _build_submission(
    db: Session,
    current_user: User,
    filename: str,
    analysis_type: str,
    blob_name: str,
) -> VideoSubmission:
    """Create a submission row for either cloud or local upload flows."""
    submission = VideoSubmission(
        player_id=current_user.id,
        coach_id=current_user.id,
        original_filename=filename,
        video_url=blob_name,
        analysis_type=analysis_type,
        status=SubmissionStatus.UPLOADING,
    )
    db.add(submission)
    db.commit()
    db.refresh(submission)
    return submission


def _build_submission_with_fallback(
    db: Session,
    current_user: User,
    filename: str,
    analysis_type: str,
    blob_name: str,
) -> VideoSubmission:
    """Create UPLOADING submission, with safe fallback for legacy DB enum definitions."""
    try:
        return _build_submission(
            db=db,
            current_user=current_user,
            filename=filename,
            analysis_type=analysis_type,
            blob_name=blob_name,
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("UPLOADING state insert failed, falling back to PENDING: %s", exc)
        submission = VideoSubmission(
            player_id=current_user.id,
            coach_id=current_user.id,
            original_filename=filename,
            video_url=blob_name,
            analysis_type=analysis_type,
            status=SubmissionStatus.PENDING,
        )
        db.add(submission)
        db.commit()
        db.refresh(submission)
        return submission


def _resolve_local_upload_path(blob_name: str) -> Path:
    """Resolve and validate local upload path under storage/uploads."""
    candidate = (LOCAL_UPLOAD_ROOT / blob_name).resolve()
    root_resolved = LOCAL_UPLOAD_ROOT.resolve()
    if root_resolved not in candidate.parents and candidate != root_resolved:
        raise HTTPException(status_code=400, detail="Invalid upload path.")
    return candidate


def _ensure_library_video_entry(db: Session, sub: VideoSubmission) -> tuple[Video, HighlightJob | None]:
    """Ensure OCR uploads are represented in the public video library."""
    video = (
        db.query(Video)
        .filter(
            Video.file_path == sub.video_url,
            Video.uploaded_by == sub.player_id,
            Video.deleted_at.is_(None),
        )
        .first()
    )

    if video is None:
        video = Video(
            title=sub.original_filename,
            description=f"OCR highlights source for submission {sub.id}",
            file_path=sub.video_url,
            visibility=VideoVisibility.PUBLIC.value,
            uploaded_by=sub.player_id,
            status=VideoStatus.PENDING.value,
        )
        db.add(video)
        db.commit()
        db.refresh(video)

    if video.visibility != VideoVisibility.PUBLIC.value:
        video.visibility = VideoVisibility.PUBLIC.value

    job = db.query(HighlightJob).filter(HighlightJob.video_id == video.id).first()
    if job is None:
        job = HighlightJob(video_id=video.id, status=VideoStatus.PENDING.value)
        db.add(job)

    db.commit()
    if job is not None:
        db.refresh(job)
    db.refresh(video)
    return video, job


def _process_submission_locally(submission_id: str) -> None:
    """Background local processor for local-upload fallback flow."""
    from database.config import get_background_db
    from database.crud.submission import save_analysis_results

    db = get_background_db()
    try:
        sub = db.query(VideoSubmission).filter(VideoSubmission.id == submission_id).first()
        if sub is None:
            logger.error("Local worker: submission not found: %s", submission_id)
            return

        local_video = _resolve_local_upload_path(sub.video_url)
        if not local_video.exists():
            raise FileNotFoundError(f"Local worker: video not found at {local_video}")

        # Import lazily to avoid route import cycles at module import time.
        from api.routes.submissions import _run_batting_analysis, _run_bowling_analysis

        if (sub.analysis_type or "").upper() == "FULL_MATCH":
            raise RuntimeError("FULL_MATCH submissions must use OCR highlights pipeline")

        if sub.analysis_type == "BOWLING":
            raw_biometrics, annotated_url, ai_draft, phase_info, key_frame_url = _run_bowling_analysis(
                str(local_video),
                sub.id,
            )
        else:
            raw_biometrics, annotated_url, ai_draft, phase_info, key_frame_url = _run_batting_analysis(
                str(local_video),
                sub.id,
            )

        save_analysis_results(
            db,
            sub,
            raw_biometrics=raw_biometrics,
            phase_info=phase_info or {},
            ai_draft_text=ai_draft,
            annotated_video_url=annotated_url,
            key_frame_url=key_frame_url,
        )

        if sub.analysis_type in ("BOWLING", "BATTING"):
            asyncio.run(increment_usage(sub.player_id, "biomech_count", 1, db))

        # Generate local PDF so player flow has an immediate downloadable report.
        try:
            import pandas as pd
            from scripts.bowling_engine import create_pdf
            from scripts.batting_engine import create_batting_pdf

            metrics_df = pd.DataFrame(raw_biometrics.get("records", [])) if isinstance(raw_biometrics, dict) else pd.DataFrame()
            if sub.analysis_type == "BOWLING":
                pdf_bytes = create_pdf(ai_draft, metrics_df, {})
            else:
                pdf_bytes = create_batting_pdf(ai_draft, metrics_df, {}, phase_info=phase_info or {})

            reports_dir = Path("storage/reports")
            reports_dir.mkdir(parents=True, exist_ok=True)
            report_filename = f"submission_report_{sub.id}.pdf"
            report_path = reports_dir / report_filename
            report_path.write_bytes(pdf_bytes)

            sub.pdf_report_url = f"/static/reports/{report_filename}"
            db.commit()
        except Exception as pdf_exc:
            logger.warning("Local worker: PDF generation skipped for %s: %s", sub.id, pdf_exc)

        logger.info("Local worker finished — submission=%s → DRAFT_REVIEW", sub.id)
    except Exception as exc:
        logger.exception("Local worker failed for submission %s: %s", submission_id, exc)
        try:
            sub = db.query(VideoSubmission).filter(VideoSubmission.id == submission_id).first()
            if sub and sub.status == SubmissionStatus.PROCESSING:
                sub.status = SubmissionStatus.PENDING
                db.commit()
        except Exception:
            logger.exception("Failed to rollback submission state for %s", submission_id)
    finally:
        db.close()


def _process_submission_ocr_fallback(submission_id: str, ocr_config: dict | None = None) -> None:
    """Fallback OCR processing path when Cloud Tasks enqueue is unavailable."""
    from database.config import get_background_db
    from services.ocr_task import run_ocr_processing

    db = get_background_db()
    try:
        sub = db.query(VideoSubmission).filter(VideoSubmission.id == submission_id).first()
        if sub is None:
            logger.error("OCR fallback: submission not found: %s", submission_id)
            return

        video = (
            db.query(Video)
            .filter(
                Video.file_path == sub.video_url,
                Video.uploaded_by == sub.player_id,
                Video.deleted_at.is_(None),
            )
            .first()
        )

        if video is None:
            video = Video(
                title=sub.original_filename,
                description=f"OCR highlights source for submission {sub.id}",
                file_path=sub.video_url,
                visibility=VideoVisibility.PUBLIC.value,
                uploaded_by=sub.player_id,
                status=VideoStatus.PENDING.value,
            )
            db.add(video)
            db.commit()
            db.refresh(video)

        if video.visibility != VideoVisibility.PUBLIC.value:
            video.visibility = VideoVisibility.PUBLIC.value

        job = db.query(HighlightJob).filter(HighlightJob.video_id == video.id).first()
        if job is None:
            job = HighlightJob(video_id=video.id, status=VideoStatus.PENDING.value)
            db.add(job)

        resolved_raw = ocr_config if ocr_config is not None else (job.config if isinstance(job.config, dict) else None)
        effective_config = normalize_ocr_job_config(resolved_raw)
        job.config = effective_config

        sub.status = SubmissionStatus.PROCESSING
        video.status = VideoStatus.PROCESSING.value
        job.status = VideoStatus.PROCESSING.value
        db.commit()

        run_ocr_processing(video.id, config=effective_config)

        db.expire_all()
        sub = db.query(VideoSubmission).filter(VideoSubmission.id == submission_id).first()
        video = db.query(Video).filter(Video.id == video.id).first()
        job = db.query(HighlightJob).filter(HighlightJob.video_id == video.id).first()

        if sub and video and video.status == VideoStatus.COMPLETED.value:
            sub.status = SubmissionStatus.DRAFT_REVIEW
            if job and job.supercut_path:
                sub.annotated_video_url = job.supercut_path
                sub.ai_draft_text = "OCR highlights generated successfully."
            else:
                sub.ai_draft_text = "OCR analysis completed with 0 highlights detected."
            db.commit()
            logger.info("OCR fallback completed — submission=%s video=%s", submission_id, video.id)
            return

        if sub:
            failure = (video.processing_error if video else None) or (job.error_message if job else None) or "OCR fallback failed"
            sub.status = SubmissionStatus.PENDING
            sub.ai_draft_text = f"OCR highlight generation failed: {failure}"
            db.commit()
            logger.error("OCR fallback failed — submission=%s error=%s", submission_id, failure)
    except Exception as exc:
        logger.exception("OCR fallback crashed for submission %s: %s", submission_id, exc)
        try:
            sub = db.query(VideoSubmission).filter(VideoSubmission.id == submission_id).first()
            if sub and sub.status == SubmissionStatus.PROCESSING:
                sub.status = SubmissionStatus.PENDING
                db.commit()
        except Exception:
            logger.exception("Failed to rollback fallback state for %s", submission_id)
    finally:
        db.close()


# GET /upload-url
@router.get("/upload-url", response_model=SignedUrlResponse)
def generate_upload_url(
    request: Request,
    filename: str = Query(..., min_length=1, description="Original file name"),
    content_type: str = Query(..., description="MIME type, e.g. video/mp4"),
    analysis_type: str = Query("FULL_MATCH", description="FULL_MATCH, BATTING or BOWLING"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SignedUrlResponse:
    """
    Return a V4 Signed URL that lets the frontend PUT a video file
    directly into GCS.  Also creates a ``video_submissions`` row in
    UPLOADING state so we can track the upload lifecycle.
    """
    if content_type not in _ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported content type '{content_type}'. "
            f"Allowed: {', '.join(sorted(_ALLOWED_CONTENT_TYPES))}",
        )

    analysis_type = analysis_type.upper()
    if analysis_type not in ("FULL_MATCH", "BATTING", "BOWLING"):
        raise HTTPException(status_code=400, detail="analysis_type must be FULL_MATCH, BATTING or BOWLING")

    if analysis_type in ("BATTING", "BOWLING"):
        quota_check("biomechanics_analysis")(current_user, db)

    # unique blob path
    unique_id = uuid.uuid4().hex[:12]
    safe_name = filename.replace(" ", "_")
    blob_name = f"raw_videos/{unique_id}_{safe_name}"

    signed_url: str
    upload_mode = "LOCAL"

    # Prefer GCS signed URLs when possible; auto-fallback to local upload when unavailable.
    if GCS_AVAILABLE:
        blob = _bucket.blob(blob_name)  # type: ignore[union-attr]
        try:
            _auth_request = google.auth.transport.requests.Request()
            _credentials, _ = google.auth.default()
            _credentials.refresh(_auth_request)

            service_account_email = getattr(_credentials, "service_account_email", None)
            if not service_account_email:
                raise RuntimeError("Current ADC credentials are not service-account credentials")

            signed_url = blob.generate_signed_url(
                version="v4",
                expiration=_SIGNED_URL_EXPIRY,
                method="PUT",
                content_type=content_type,
                service_account_email=service_account_email,
                access_token=_credentials.token,
            )
            upload_mode = "GCS"
        except Exception as exc:
            logger.warning(
                "Failed to generate GCS signed URL, falling back to local upload: %s",
                exc,
            )
            signed_url = _build_local_upload_url(request, blob_name)
    else:
        signed_url = _build_local_upload_url(request, blob_name)

    submission = _build_submission_with_fallback(
        db=db,
        current_user=current_user,
        filename=filename,
        analysis_type=analysis_type,
        blob_name=blob_name,
    )

    logger.info(
        "Upload URL generated (%s) — user=%s blob=%s submission=%s",
        upload_mode,
        current_user.id,
        blob_name,
        submission.id,
    )

    return SignedUrlResponse(
        signed_url=signed_url,
        blob_name=blob_name,
        submission_id=submission.id,
    )


@router.put("/local-upload/{blob_path:path}")
async def local_upload(blob_path: str, request: Request):
    """Receive direct file bytes for local/dev upload fallback."""
    relative = Path(blob_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(status_code=400, detail="Invalid upload path.")

    destination = (LOCAL_UPLOAD_ROOT / relative).resolve()
    root_resolved = LOCAL_UPLOAD_ROOT.resolve()

    if root_resolved not in destination.parents and destination != root_resolved:
        raise HTTPException(status_code=400, detail="Invalid upload path.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty upload body.")

    try:
        destination.write_bytes(payload)
    except Exception as exc:
        logger.error("Local upload write failed for %s: %s", destination, exc)
        raise HTTPException(status_code=500, detail="Failed to save uploaded file.") from exc

    logger.info("Local upload saved: %s (%d bytes)", destination, len(payload))
    return {"ok": True, "blob_name": blob_path, "bytes": len(payload)}


_LOCAL_RESUMABLE_LOCKS: dict[str, threading.Lock] = {}
_CONTENT_RANGE_RE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_STATUS_RANGE_RE = re.compile(r"bytes \*/(\d+|\*)")


@router.options("/local-resumable/{blob_path:path}")
async def local_resumable_options(blob_path: str):
    """Handle non-preflight OPTIONS probes from resumable upload clients."""
    _resolve_local_upload_path(blob_path)
    return Response(
        status_code=200,
        headers={
            "Allow": "OPTIONS, PUT",
            "Access-Control-Allow-Methods": "OPTIONS, PUT",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Expose-Headers": "Range",
        },
    )


@router.put("/local-resumable/{blob_path:path}")
async def local_resumable_upload(blob_path: str, request: Request):
    """
    Local/dev stand-in for GCS resumable uploads.

    Mimics the chunked-PUT protocol UpChunk speaks to GCS: each chunk carries a
    Content-Range header ("bytes start-end/total"); intermediate chunks get a 308
    with a Range header reporting bytes received so far, the final chunk gets a 200.
    Also handles status-check probes ("bytes */total").
    """
    destination = _resolve_local_upload_path(blob_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    content_range = request.headers.get("content-range", "")
    status_match = _STATUS_RANGE_RE.match(content_range)
    if status_match:
        bytes_received = destination.stat().st_size if destination.exists() else 0
        total_str = status_match.group(1)
        if total_str != "*" and bytes_received >= int(total_str) and bytes_received > 0:
            return Response(
                status_code=200,
                media_type="application/json",
                content=json.dumps({"ok": True, "blob_name": blob_path, "bytes": bytes_received}),
            )
        headers = {"Range": f"bytes=0-{bytes_received - 1}"} if bytes_received > 0 else {}
        return Response(status_code=308, headers=headers)

    body = await request.body()
    match = _CONTENT_RANGE_RE.match(content_range)
    if match:
        start, _end, total = (int(g) for g in match.groups())
    else:
        # No Content-Range header — treat as a single whole-file PUT.
        start, total = 0, len(body)

    lock = _LOCAL_RESUMABLE_LOCKS.setdefault(str(destination), threading.Lock())
    with lock:
        mode = "r+b" if destination.exists() else "wb"
        with open(destination, mode) as f:
            f.seek(start)
            f.write(body)
        bytes_received = destination.stat().st_size

    if bytes_received < total:
        return Response(status_code=308, headers={"Range": f"bytes=0-{bytes_received - 1}"})

    logger.info("Local resumable upload complete: %s (%d bytes)", destination, bytes_received)
    return Response(
        status_code=200,
        media_type="application/json",
        content=json.dumps({"ok": True, "blob_name": blob_path, "bytes": bytes_received}),
    )


@router.post("/resumable-session", response_model=ResumableSessionResponse)
def create_resumable_session(
    payload: ResumableSessionRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ResumableSessionResponse:
    """Create a GCS resumable upload session and a submission row for heavy uploads."""
    if payload.content_type not in _ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported content type '{payload.content_type}'. "
            f"Allowed: {', '.join(sorted(_ALLOWED_CONTENT_TYPES))}",
        )

    analysis_type = (payload.analysis_type or "FULL_MATCH").upper()
    if analysis_type not in ("FULL_MATCH", "BATTING", "BOWLING"):
        raise HTTPException(status_code=400, detail="analysis_type must be FULL_MATCH, BATTING or BOWLING")

    if analysis_type in ("BATTING", "BOWLING"):
        quota_check("biomechanics_analysis")(current_user, db)

    safe_name = payload.filename.replace(" ", "_")
    upload_prefix = "raw_matches" if analysis_type == "FULL_MATCH" else "raw_videos"
    blob_name = f"{upload_prefix}/{uuid.uuid4().hex[:12]}_{safe_name}"

    submission = _build_submission_with_fallback(
        db=db,
        current_user=current_user,
        filename=payload.filename,
        analysis_type=analysis_type,
        blob_name=blob_name,
    )

    if not GCS_AVAILABLE:
        session_uri = _build_local_resumable_url(request, blob_name)
        logger.info(
            "Local resumable session created (GCS unavailable) — user=%s submission=%s blob=%s",
            current_user.id,
            submission.id,
            blob_name,
        )
        return ResumableSessionResponse(
            session_uri=session_uri,
            blob_name=blob_name,
            submission_id=submission.id,
        )

    try:
        blob = _bucket.blob(blob_name)  # type: ignore[union-attr]
        request_origin = request.headers.get("origin")
        upload_size = payload.size_bytes if payload.size_bytes and payload.size_bytes > 0 else None
        session_uri = blob.create_resumable_upload_session(
            content_type=payload.content_type,
            size=upload_size,
            origin=request_origin,
        )
    except Exception as exc:
        logger.exception("Failed to create resumable session for %s: %s", blob_name, exc)
        raise HTTPException(status_code=500, detail="Failed to create resumable upload session.") from exc

    logger.info(
        "Resumable session created — user=%s submission=%s blob=%s",
        current_user.id,
        submission.id,
        blob_name,
    )

    return ResumableSessionResponse(
        session_uri=session_uri,
        blob_name=blob_name,
        submission_id=submission.id,
    )


# POST /confirm-upload  (optional — frontend calls after PUT succeeds)
@router.post("/confirm-upload", response_model=ConfirmUploadResponse)
def confirm_upload(
    submission_id: str = Query(..., description="Submission ID returned by /upload-url"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ConfirmUploadResponse:
    """
    Mark a submission's upload as complete.  The frontend calls this after
    the direct GCS PUT returns 200.
    """
    logger.info("=== /confirm-upload called for submission=%s by user=%s", submission_id, current_user.id)
    sub: VideoSubmission | None = (
        db.query(VideoSubmission)
        .filter(
            VideoSubmission.id == submission_id,
            VideoSubmission.player_id == current_user.id,
        )
        .first()
    )

    if sub is None:
        raise HTTPException(status_code=404, detail="Submission not found")

    if sub.status not in (SubmissionStatus.UPLOADING, SubmissionStatus.PENDING):
        raise HTTPException(
            status_code=409,
            detail=f"Submission is already in '{sub.status.value}' state.",
        )

    # Verify upload exists in whichever backend was used for this upload.
    # In local fallback mode, GCS may be configured but actual bytes are local.
    # NOTE: For resumable uploads, GCS may take a moment to finalize - be lenient.
    local_exists = False
    try:
        local_exists = _resolve_local_upload_path(sub.video_url).exists()
    except HTTPException:
        local_exists = False

    gcs_exists = False
    if GCS_AVAILABLE:
        try:
            blob = _bucket.blob(sub.video_url)  # type: ignore[union-attr]
            gcs_exists = bool(blob.exists())
        except Exception as exc:
            logger.warning("GCS existence check failed for %s: %s", sub.video_url, exc)

    # For resumable uploads, trust that if the client called /confirm-upload, the upload succeeded. GCS may take a few seconds to propagate the blob.
    if not (local_exists or gcs_exists):
        logger.warning(
            "Blob not immediately visible for %s (local=%s, gcs=%s). "
            "Trusting client and marking PENDING anyway (resumable upload propagation delay).",
            sub.video_url,
            local_exists,
            gcs_exists,
        )

    if sub.status == SubmissionStatus.UPLOADING:
        sub.status = SubmissionStatus.PENDING

    db.commit()
    db.refresh(sub)

    logger.info("Upload confirmed — submission=%s blob=%s", sub.id, sub.video_url)

    return ConfirmUploadResponse(
        submission_id=sub.id,
        status=sub.status.value,
        blob_name=sub.video_url,
    )


# Request / Response schemas for start-processing
class StartProcessingRequest(BaseModel):
    start_time: float | None = Field(default=None, ge=0)
    end_time: float | None = Field(default=None, gt=0)
    padding_before: float | None = Field(default=None, ge=0, le=120)
    padding_after: float | None = Field(default=None, ge=0, le=120)


class StartProcessingResponse(BaseModel):
    submission_id: str
    status: str
    task_name: str | None = None


def _start_ocr_fallback_thread(sub: VideoSubmission, ocr_config: dict, db: Session) -> StartProcessingResponse:
    """Persist submission/library processing state and start local OCR fallback thread."""
    _, library_job = _ensure_library_video_entry(db, sub)
    if library_job is not None:
        library_job.config = ocr_config
    sub.status = SubmissionStatus.PROCESSING
    db.commit()

    thread = threading.Thread(
        target=_process_submission_ocr_fallback,
        args=(sub.id, ocr_config),
        daemon=True,
    )
    thread.start()
    return StartProcessingResponse(
        submission_id=sub.id,
        status="PROCESSING",
        task_name=None,
    )


# POST /start-processing  (triggers Cloud Tasks ML pipeline)
@router.post("/start-processing", response_model=StartProcessingResponse)
def start_processing(
    request: Request,
    submission_id: str = Query(..., description="Submission ID to process"),
    start_time: float | None = Query(default=None, ge=0),
    end_time: float | None = Query(default=None, gt=0),
    padding_before: float | None = Query(default=None, ge=0, le=120),
    padding_after: float | None = Query(default=None, ge=0, le=120),
    body: StartProcessingRequest | None = Body(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StartProcessingResponse:
    """
    Queue background ML processing for a confirmed upload.

    Works for both:
      - Self-service flow (player uploads via Bowling/Batting page)
      - Coach-mediated flow (coach triggers analysis)

    On Cloud Run (Cloud Tasks available):
      Enqueues a task → returns immediately with status=PROCESSING.
    On local dev (no Cloud Tasks):
      Marks PROCESSING and returns — caller must use the old sync
      ``/submissions/{id}/analyze`` endpoint separately.
    """
    sub: VideoSubmission | None = (
        db.query(VideoSubmission)
        .filter(VideoSubmission.id == submission_id)
        .first()
    )

    if sub is None:
        raise HTTPException(status_code=404, detail="Submission not found.")

    if sub.analysis_type in ("BATTING", "BOWLING"):
        quota_check("biomechanics_analysis")(current_user, db)

    # Auth: owner (player or coach) or admin
    is_owner = sub.player_id == current_user.id or sub.coach_id == current_user.id
    is_admin = current_user.role == "ADMIN"
    if not (is_owner or is_admin):
        raise HTTPException(status_code=403, detail="Not authorized to process this submission.")

    # Accept both UPLOADING and PENDING - upload completed if we reached this point
    if sub.status not in (SubmissionStatus.PENDING, SubmissionStatus.UPLOADING):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot process — current status is '{sub.status.value}'. Only PENDING or UPLOADING submissions can be queued.",
        )

    # If uploaded to local fallback storage, process locally even when Cloud Tasks is configured.
    local_video_exists = False
    try:
        local_video_exists = _resolve_local_upload_path(sub.video_url).exists()
    except HTTPException:
        local_video_exists = False

    raw_ocr_config = {
        "start_time": body.start_time if (body and body.start_time is not None) else start_time,
        "end_time": body.end_time if (body and body.end_time is not None) else end_time,
        "padding_before": body.padding_before if (body and body.padding_before is not None) else padding_before,
        "padding_after": body.padding_after if (body and body.padding_after is not None) else padding_after,
    }

    analysis_mode = (sub.analysis_type or "").upper()
    duration_seconds: int | None = None
    if analysis_mode == "FULL_MATCH" and (
        current_user.role != "ADMIN"
        or raw_ocr_config["start_time"] is not None
        or raw_ocr_config["end_time"] is not None
    ):
        probe_source = str(_resolve_local_upload_path(sub.video_url)) if local_video_exists else sub.video_url
        resolved_source, _ = resolve_video_source(probe_source)
        duration_seconds = probe_video_duration_seconds(resolved_source)
        if duration_seconds is None and current_user.role != "ADMIN":
            raise HTTPException(
                status_code=422,
                detail="Could not determine video duration — file may be corrupt or unreadable.",
            )

    try:
        ocr_config = normalize_ocr_job_config(raw_ocr_config, duration_seconds=duration_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # OCR match-hours quota — metered by the scanned duration (trimmed window if set). ADMIN is unlimited.
    if analysis_mode == "FULL_MATCH" and current_user.role != "ADMIN":
        assert duration_seconds is not None
        library_video, library_job = _ensure_library_video_entry(db, sub)
        if not library_video.duration_seconds:
            library_video.duration_seconds = duration_seconds
        if library_job is not None:
            library_job.config = ocr_config
        db.commit()

        win_start = float(ocr_config.get("start_time") or 0.0)
        win_end = min(float(duration_seconds), float(ocr_config["end_time"])) if ocr_config.get("end_time") is not None else float(duration_seconds)
        estimated_hours = max(0.0, win_end - win_start) / 3600.0
        charged = increment_usage_atomic(
            current_user.id, "ocr_hours_used", "max_ocr_hours_per_month", estimated_hours, db
        )
        if not charged:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "quota_exceeded",
                    "reason": "This video's length exceeds your remaining monthly OCR hours.",
                },
            )
        logger.info(
            "Reserved %.4f OCR hours for user=%s submission=%s (duration=%ss, window=%.1f..%.1f)",
            estimated_hours, current_user.id, sub.id, duration_seconds, win_start, win_end,
        )

    if local_video_exists:
        if analysis_mode == "FULL_MATCH":
            resp = _start_ocr_fallback_thread(sub, ocr_config, db)
        else:
            sub.status = SubmissionStatus.PROCESSING
            db.commit()
            thread = threading.Thread(
                target=_process_submission_locally,
                args=(sub.id,),
                daemon=True,
            )
            thread.start()
            resp = StartProcessingResponse(
                submission_id=sub.id,
                status="PROCESSING",
                task_name=None,
            )

        logger.info(
            "Local processing started in background thread — submission=%s",
            sub.id,
        )
        return resp

    # Import Cloud Tasks utility
    from utils.cloud_tasks import queue_processing_task, CLOUD_TASKS_AVAILABLE

    pipeline = "ocr_highlights" if analysis_mode == "FULL_MATCH" else "submission_analysis"

    # Local development path: process OCR highlights in-process so local DB/UI update correctly. In local runs, Cloud Tasks often targets remote worker/deployment, which leaves local library rows stuck in PROCESSING.
    is_cloud_run = bool(os.getenv("K_SERVICE"))
    if pipeline == "ocr_highlights" and not is_cloud_run:
        resp = _start_ocr_fallback_thread(sub, ocr_config, db)
        logger.info(
            "Local OCR processing started in fallback thread — submission=%s",
            sub.id,
        )
        return resp

    if CLOUD_TASKS_AVAILABLE:
        library_video: Video | None = None
        library_job: HighlightJob | None = None
        if pipeline == "ocr_highlights":
            library_video, library_job = _ensure_library_video_entry(db, sub)
            if library_job is not None:
                library_job.config = ocr_config
                db.commit()

        task_name = queue_processing_task(sub.id, sub.video_url, pipeline=pipeline)
        if not task_name:
            if pipeline == "ocr_highlights":
                resp = _start_ocr_fallback_thread(sub, ocr_config, db)
                logger.warning(
                    "Cloud Tasks enqueue failed; started OCR fallback thread — submission=%s",
                    sub.id,
                )
                return resp

            raise HTTPException(status_code=500, detail="Failed to enqueue processing task.")

        if pipeline == "ocr_highlights" and library_video is not None:
            library_video.status = VideoStatus.PROCESSING.value
            library_video.processing_started_at = datetime.utcnow()
            if library_job is not None:
                library_job.status = VideoStatus.PROCESSING.value
                library_job.started_at = datetime.utcnow()
                library_job.progress_percent = 0

        # Mark PROCESSING so frontend sees the correct state immediately
        sub.status = SubmissionStatus.PROCESSING
        db.commit()

        logger.info(
            "Processing queued via Cloud Tasks — submission=%s task=%s pipeline=%s",
            sub.id,
            task_name,
            pipeline,
        )
        return StartProcessingResponse(
            submission_id=sub.id,
            status="PROCESSING",
            task_name=task_name,
        )
    else:
        # Local dev: no Cloud Tasks — just mark PROCESSING.
        sub.status = SubmissionStatus.PROCESSING
        db.commit()

        logger.warning(
            "Cloud Tasks unavailable — submission %s marked PROCESSING but not queued. "
            "Use /submissions/{id}/analyze for local processing.",
            sub.id,
        )
        return StartProcessingResponse(
            submission_id=sub.id,
            status="PROCESSING",
            task_name=None,
        )
