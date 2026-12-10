"""
Video processing API routes.

Handles:
- Video upload (file + metadata)
- Public library browsing
- Private dashboard management
- Event filtering
- Legacy processing endpoints
"""

from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, UploadFile, File, Form, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, HttpUrl
from typing import Optional, List
from pathlib import Path
from datetime import datetime
import logging
import shutil
import tempfile
import time
import uuid
import os
import re

from utils.config import settings
from utils.auth import get_current_user, get_optional_user, require_role, verify_access_token
from utils.youtube import download_youtube_video, validate_youtube_url
from database.config import get_db
from database.models.user import User
from database.models.video import Video, HighlightEvent, HighlightJob, VideoStatus, VideoVisibility
from schemas.video import (
    VideoUploadRequest, VideoUpdateRequest, VideoResponse, VideoListResponse,
    HighlightEventResponse, VideoEventsResponse
)
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

# Optional GCS storage for large video binaries
GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "")
_gcs_bucket = None
try:
    from google.cloud import storage as gcs

    if GCS_BUCKET_NAME:
        _gcs_bucket = gcs.Client().bucket(GCS_BUCKET_NAME)
except Exception as _gcs_err:
    logger.warning("Videos route GCS init failed: %s", _gcs_err)


def _upload_local_to_gcs(local_path: Path, blob_name: str) -> str | None:
    """Upload a local file to GCS and return public URL; None if GCS unavailable."""
    if _gcs_bucket is None:
        return None
    blob = _gcs_bucket.blob(blob_name)
    blob.upload_from_filename(str(local_path))
    return f"https://storage.googleapis.com/{GCS_BUCKET_NAME}/{blob_name}"


def _commit_with_retry(db: Session, *, action: str, max_retries: int = 3) -> None:
    """Commit with retry for transient DB disconnects (e.g., pooled Postgres drops)."""
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            db.commit()
            return
        except OperationalError as exc:
            last_error = exc
            db.rollback()
            if attempt < max_retries - 1:
                backoff_seconds = 0.5 * (attempt + 1)
                logger.warning(
                    "DB commit failed for %s (attempt %s/%s): %s. Retrying in %.1fs",
                    action,
                    attempt + 1,
                    max_retries,
                    exc,
                    backoff_seconds,
                )
                time.sleep(backoff_seconds)
                continue
            break

    logger.error("DB commit failed permanently for %s: %s", action, last_error)
    raise HTTPException(
        status_code=503,
        detail="Database connection temporarily unavailable. Please retry.",
    )


def _refresh_video_with_retry(db: Session, video: Video, *, action: str) -> Video:
    """Refresh inserted video with one fallback query when refresh hits a dropped connection."""
    try:
        db.refresh(video)
        return video
    except OperationalError as exc:
        logger.warning(
            "DB refresh failed for %s: %s. Retrying via query.", action, exc)
        db.rollback()
        fetched = db.query(Video).filter(Video.id == video.id).first()
        if fetched is None:
            raise HTTPException(
                status_code=503,
                detail="Upload saved but could not re-read database row. Please retry.",
            )
        return fetched


def _extract_teams_from_title(title: str) -> Optional[str]:
    """Best-effort extraction of teams from common cricket title formats."""
    if not title:
        return None

    candidate = title.split("|")[0].strip()
    candidate = re.sub(r"\s+", " ", candidate)
    match = re.search(
        r"([A-Za-z][A-Za-z .&'\-]{1,30})\s+(?:v(?:s)?\.?)\s+([A-Za-z][A-Za-z .&'\-]{1,30})",
        candidate,
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    team_one = match.group(1).strip(" -|")
    team_two = match.group(2).strip(" -|")
    if len(team_one) < 2 or len(team_two) < 2:
        return None

    return f"{team_one} vs {team_two}"

# Lazy import for legacy engine functions


def get_engine_functions():
    from src.engine import (
        download_video,
        fetch_match_data,
        generate_highlights,
        create_highlight_reel,
    )
    return download_video, fetch_match_data, generate_highlights, create_highlight_reel


router = APIRouter(prefix="/videos", tags=["videos"])

# ============ Storage Configuration ============
# Cloud Run is stateless — write to /tmp/ (tmpfs). Local dev uses storage/.
_USE_TMP = os.getenv("CLOUD_RUN", "").lower() in ("1", "true", "yes")
UPLOAD_DIR = Path(tempfile.gettempdir()) / "uploads" if _USE_TMP else Path("storage/uploads")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Shared constraints for file uploads
ALLOWED_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm"}
CHUNK_SIZE = 8192  # 8KB chunks for streaming
MAX_FILE_SIZE = int(os.getenv("MAX_UPLOAD_SIZE_MB", "10000")
                    ) * 1024 * 1024  # Default: 10GB


async def _store_uploaded_file(*, file: UploadFile, video_id: str) -> tuple[str, str, int]:
    """
    Persist an uploaded binary to local disk (streaming) and optionally to GCS.
    Returns (file_ext, storage_path, file_size_bytes).
    """
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type. Allowed: {', '.join(ALLOWED_EXTENSIONS)}",
        )

    logger.info("Max upload size: %.2fGB",
                MAX_FILE_SIZE / (1024 * 1024 * 1024))

    file_path = UPLOAD_DIR / f"{video_id}{file_ext}"

    try:
        total_size = 0
        with open(file_path, "wb") as buffer:
            while chunk := await file.read(CHUNK_SIZE):
                total_size += len(chunk)
                if total_size > MAX_FILE_SIZE:
                    buffer.close()
                    file_path.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"File too large. Maximum size: {MAX_FILE_SIZE // (1024 * 1024)}MB. "
                            "For videos >10GB, use YouTube URL upload (supports up to 12GB)."
                        ),
                    )
                buffer.write(chunk)

        file_size = file_path.stat().st_size
        logger.info("File uploaded: %s%s (%.2fMB)", video_id,
                    file_ext, file_size / (1024 * 1024))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to save file: %s", e)
        file_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail=f"Failed to save video file: {str(e)}")

    storage_path = str(file_path)
    if _gcs_bucket is not None:
        try:
            gcs_blob = f"videos/raw/{video_id}{file_ext}"
            gcs_url = _upload_local_to_gcs(file_path, gcs_blob)
            if gcs_url:
                storage_path = gcs_url
                file_path.unlink(missing_ok=True)
                logger.info("Video uploaded to GCS: %s", gcs_blob)
        except Exception as gcs_err:
            logger.warning(
                "GCS upload failed, keeping local file: %s", gcs_err)

    return file_ext, storage_path, file_size


# ============ Video Upload Endpoints ============

@router.post("/upload", response_model=VideoResponse, status_code=201)
async def upload_video(
    file: UploadFile = File(...),
    title: str = Form(...),
    description: Optional[str] = Form(None),
    match_date: Optional[str] = Form(None),
    teams: Optional[str] = Form(None),
    venue: Optional[str] = Form(None),
    visibility: str = Form("private"),
    padding_before: float = Form(12.0),
    padding_after: float = Form(8.0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload a video file with metadata.

    **Access Control:** 
    - ADMIN: Can upload to public library
    - COACH (Premium): Can upload to private dashboard
    - PLAYER (Free): Cannot upload

    **File Constraints:**
    - Max size: 10GB
    - Formats: mp4, mkv, avi, mov, webm
    """
    # Enforce visibility rules
    if visibility == "public" and current_user.role != "ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Only admins can upload to public library"
        )

    # Generate unique filename
    video_id = str(uuid.uuid4())
    file_ext, storage_path, file_size = await _store_uploaded_file(file=file, video_id=video_id)

    # Parse match_date if provided
    parsed_date = None
    if match_date:
        try:
            parsed_date = datetime.fromisoformat(match_date)
        except ValueError:
            pass

    # Create video record
    video = Video(
        id=video_id,
        title=title,
        description=description,
        file_path=storage_path,
        file_size_bytes=file_size,
        match_date=parsed_date,
        teams=teams,
        venue=venue,
        visibility=visibility,
        uploaded_by=current_user.id,
        status=VideoStatus.PENDING.value,
    )

    db.add(video)
    _commit_with_retry(db, action="file upload video insert")
    video = _refresh_video_with_retry(
        db, video, action="file upload video insert")

    logger.info(f"Video uploaded: {video.id} by {current_user.email}")

    return VideoResponse(
        id=video.id,
        title=video.title,
        description=video.description,
        duration_seconds=video.duration_seconds,
        match_date=video.match_date,
        teams=video.teams,
        venue=video.venue,
        visibility=video.visibility,
        status=video.status,
        total_events=video.total_events or 0,
        total_fours=video.total_fours or 0,
        total_sixes=video.total_sixes or 0,
        total_wickets=video.total_wickets or 0,
        uploaded_by=video.uploaded_by,
        created_at=video.created_at,
    )


@router.post("/upload/youtube", response_model=VideoResponse, status_code=201)
async def upload_youtube_video(
    url: str = Form(...),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    match_date: Optional[str] = Form(None),
    teams: Optional[str] = Form(None),
    venue: Optional[str] = Form(None),
    visibility: str = Form("private"),
    transient: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(["ADMIN", "COACH"])),
):
    """
    Upload a video from YouTube URL.

    **Access Control:** 
    - ADMIN: Can upload to public library
    - COACH (Premium): Can upload to private dashboard
    - PLAYER (Free): Cannot upload

    **Process:**
    1. Validates YouTube URL
    2. Downloads video using yt-dlp
    3. Stores in uploads directory
    4. Creates video record with metadata
    """
    # Validate YouTube URL
    if not validate_youtube_url(url):
        raise HTTPException(
            status_code=400,
            detail="Invalid YouTube URL. Please provide a valid YouTube video link."
        )

    # Enforce visibility rules
    if visibility == "public" and current_user.role != "ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Only admins can upload to public library"
        )

    # For transient YouTube processing flows, ensure admin uploads land in public library after OCR completes even if older clients send private.
    if transient and current_user.role == "ADMIN":
        visibility = VideoVisibility.PUBLIC.value
    
    # Generate unique video ID
    video_id = str(uuid.uuid4())

    # Download video from YouTube
    try:
        logger.info(f"Downloading YouTube video: {url}")
        download_result = download_youtube_video(
            url=url,
            output_dir=UPLOAD_DIR,
            video_id=video_id,
        )

        file_path = Path(download_result['file_path'])
        file_size = download_result['file_size']
        duration = download_result['duration']
        youtube_title = download_result['title']

        # Use provided title or fall back to YouTube title
        final_title = title if title else youtube_title
        resolved_teams = teams.strip() if teams and teams.strip() else _extract_teams_from_title(final_title)

    except ValueError as e:
        logger.warning(f"YouTube validation error: {e}")
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )
        
    except Exception as e:
        logger.error(f"Failed to download YouTube video: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to download video from YouTube: {str(e)}"
        )

    # Parse match_date if provided
    parsed_date = None
    if match_date:
        try:
            parsed_date = datetime.fromisoformat(match_date)
        except ValueError:
            pass

    # Prefer GCS for binary storage when configured, unless this is a transient
    # source used only for immediate OCR processing.
    storage_path = str(file_path)
    if _gcs_bucket is not None and not transient:
        try:
            ext = file_path.suffix or ".mp4"
            gcs_blob = f"videos/raw/{video_id}{ext}"
            gcs_url = _upload_local_to_gcs(file_path, gcs_blob)
            if gcs_url:
                storage_path = gcs_url
                file_path.unlink(missing_ok=True)
                logger.info("YouTube video uploaded to GCS: %s", gcs_blob)
        except Exception as gcs_err:
            logger.warning(
                "YouTube GCS upload failed, keeping local file: %s", gcs_err)

    # Create video record
    video = Video(
        id=video_id,
        title=final_title,
        description=description,
        file_path=storage_path,
        file_size_bytes=file_size,
        duration_seconds=duration,
        match_date=parsed_date,
        teams=resolved_teams,
        venue=venue,
        visibility=visibility,
        uploaded_by=current_user.id,
        status=VideoStatus.PENDING.value,
    )

    db.add(video)
    _commit_with_retry(db, action="youtube upload video insert")
    video = _refresh_video_with_retry(
        db, video, action="youtube upload video insert")

    logger.info(
        f"YouTube video uploaded: {video.id} from {url} by {current_user.email}")

    return VideoResponse(
        id=video.id,
        title=video.title,
        description=video.description,
        duration_seconds=video.duration_seconds,
        match_date=video.match_date,
        teams=video.teams,
        venue=video.venue,
        visibility=video.visibility,
        status=video.status,
        total_events=video.total_events or 0,
        total_fours=video.total_fours or 0,
        total_sixes=video.total_sixes or 0,
        total_wickets=video.total_wickets or 0,
        uploaded_by=video.uploaded_by,
        created_at=video.created_at,
    )


@router.get("/all", response_model=VideoListResponse)
def list_all_videos(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    visibility: Optional[str] = Query(
        None, description="Filter by visibility: PUBLIC, PRIVATE"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(["ADMIN"])),
):
    """
    List ALL videos (Admin only).

    **Access Control:** ADMIN only.
    """
    offset = (page - 1) * per_page

    query = db.query(Video).filter(Video.deleted_at.is_(None))

    if visibility:
        query = query.filter(Video.visibility == visibility)

    total = query.count()
    videos = query.order_by(Video.created_at.desc()).offset(
        offset).limit(per_page).all()

    return VideoListResponse(
        videos=[VideoResponse(
            id=v.id,
            title=v.title,
            description=v.description,
            duration_seconds=v.duration_seconds,
            match_date=v.match_date,
            teams=v.teams,
            venue=v.venue,
            visibility=v.visibility,
            status=v.status,
            total_events=v.total_events or 0,
            total_fours=v.total_fours or 0,
            total_sixes=v.total_sixes or 0,
            total_wickets=v.total_wickets or 0,
            uploaded_by=v.uploaded_by,
            created_at=v.created_at,
            file_path=v.file_path,
            supercut_path=v.highlight_job.supercut_path if v.highlight_job else None,
            boundaries_supercut_path=v.highlight_job.boundaries_supercut_path if v.highlight_job else None,
            wickets_supercut_path=v.highlight_job.wickets_supercut_path if v.highlight_job else None,
        ) for v in videos],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/public", response_model=VideoListResponse)
def list_public_videos(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """
    List all public videos (Public Library).

    **Access:** Open to all users (including unauthenticated).
    """
    offset = (page - 1) * per_page

    query = db.query(Video).filter(
        Video.visibility == VideoVisibility.PUBLIC.value,
        Video.deleted_at.is_(None),
    )

    total = query.count()
    videos = query.order_by(Video.created_at.desc()).offset(
        offset).limit(per_page).all()

    return VideoListResponse(
        videos=[VideoResponse(
            id=v.id,
            title=v.title,
            description=v.description,
            duration_seconds=v.duration_seconds,
            match_date=v.match_date,
            teams=v.teams,
            venue=v.venue,
            visibility=v.visibility,
            status=v.status,
            total_events=v.total_events or 0,
            total_fours=v.total_fours or 0,
            total_sixes=v.total_sixes or 0,
            total_wickets=v.total_wickets or 0,
            uploaded_by=v.uploaded_by,
            created_at=v.created_at,
            file_path=v.file_path,
            supercut_path=v.highlight_job.supercut_path if v.highlight_job else None,
            boundaries_supercut_path=v.highlight_job.boundaries_supercut_path if v.highlight_job else None,
            wickets_supercut_path=v.highlight_job.wickets_supercut_path if v.highlight_job else None,
        ) for v in videos],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/private", response_model=VideoListResponse)
def list_private_videos(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(["COACH"])),
):
    """
    List user's private videos (Premium Dashboard).

    **Access Control:** COACH (Premium) only.
    """
    offset = (page - 1) * per_page

    query = db.query(Video).filter(
        Video.uploaded_by == current_user.id,
        Video.visibility == VideoVisibility.PRIVATE.value,
        Video.deleted_at.is_(None),
    )

    total = query.count()
    videos = query.order_by(Video.created_at.desc()).offset(
        offset).limit(per_page).all()

    return VideoListResponse(
        videos=[VideoResponse(
            id=v.id,
            title=v.title,
            description=v.description,
            duration_seconds=v.duration_seconds,
            match_date=v.match_date,
            teams=v.teams,
            venue=v.venue,
            visibility=v.visibility,
            status=v.status,
            total_events=v.total_events or 0,
            total_fours=v.total_fours or 0,
            total_sixes=v.total_sixes or 0,
            total_wickets=v.total_wickets or 0,
            uploaded_by=v.uploaded_by,
            created_at=v.created_at,
            file_path=v.file_path,
            supercut_path=v.highlight_job.supercut_path if v.highlight_job else None,
            boundaries_supercut_path=v.highlight_job.boundaries_supercut_path if v.highlight_job else None,
            wickets_supercut_path=v.highlight_job.wickets_supercut_path if v.highlight_job else None,
        ) for v in videos],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/mine", response_model=VideoListResponse)
def list_my_videos(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List videos uploaded by the current user (any visibility)."""
    offset = (page - 1) * per_page

    query = db.query(Video).filter(
        Video.uploaded_by == current_user.id,
        Video.deleted_at.is_(None),
    )

    total = query.count()
    videos = query.order_by(Video.created_at.desc()).offset(
        offset).limit(per_page).all()

    return VideoListResponse(
        videos=[
            VideoResponse(
                id=v.id,
                title=v.title,
                description=v.description,
                duration_seconds=v.duration_seconds,
                match_date=v.match_date,
                teams=v.teams,
                venue=v.venue,
                visibility=v.visibility,
                status=v.status,
                total_events=v.total_events or 0,
                total_fours=v.total_fours or 0,
                total_sixes=v.total_sixes or 0,
                total_wickets=v.total_wickets or 0,
                uploaded_by=v.uploaded_by,
                created_at=v.created_at,
                file_path=v.file_path,
                supercut_path=v.highlight_job.supercut_path if v.highlight_job else None,
                boundaries_supercut_path=v.highlight_job.boundaries_supercut_path if v.highlight_job else None,
                wickets_supercut_path=v.highlight_job.wickets_supercut_path if v.highlight_job else None,
            )
            for v in videos
        ],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/{video_id}", response_model=VideoResponse)
def get_video(
    video_id: str,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """
    Get video details by ID.

    **Access Control:**
    - Public videos: accessible to all (no auth required)
    - Private videos: owner or ADMIN only
    """
    video = db.query(Video).filter(Video.id == video_id,
                                   Video.deleted_at.is_(None)).first()

    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    # Check access - public videos are accessible to everyone
    if video.visibility == VideoVisibility.PRIVATE.value:
        if not current_user:
            raise HTTPException(
                status_code=401, detail="Authentication required for private videos")
        if video.uploaded_by != current_user.id and current_user.role != "ADMIN":
            raise HTTPException(status_code=403, detail="Access denied")

    # Get supercut paths from highlight_job if available
    supercut_path = None
    boundaries_supercut_path = None
    wickets_supercut_path = None
    if video.highlight_job:
        supercut_path = video.highlight_job.supercut_path
        boundaries_supercut_path = video.highlight_job.boundaries_supercut_path
        wickets_supercut_path = video.highlight_job.wickets_supercut_path

    return VideoResponse(
        id=video.id,
        title=video.title,
        description=video.description,
        duration_seconds=video.duration_seconds,
        match_date=video.match_date,
        teams=video.teams,
        venue=video.venue,
        visibility=video.visibility,
        status=video.status,
        total_events=video.total_events or 0,
        total_fours=video.total_fours or 0,
        total_sixes=video.total_sixes or 0,
        total_wickets=video.total_wickets or 0,
        uploaded_by=video.uploaded_by,
        created_at=video.created_at,
        file_path=video.file_path,
        supercut_path=supercut_path,
        boundaries_supercut_path=boundaries_supercut_path,
        wickets_supercut_path=wickets_supercut_path,
    )


_STATIC_STORAGE_MAP = {
    "highlights": "highlight",
    "clips": "trimmed",
    "uploads": "uploads",
    "reports": "reports",
    "bowling_videos": "bowling_videos",
    "batting_videos": "batting_videos",
    "submissions": "submissions",
    "submission_videos": "submission_videos",
    "temp_frames": "temp_frames",
    "coach_documents": "coach_documents",
    "coach_intro_videos": "coach_intro_videos",
    "profile_images": "profile_images",
    "coach_content": "coach_content",
}


def _resolve_local_media_path(path_str: str) -> Path:
    """Resolve stored /static/... or /storage/... URL paths to local filesystem paths."""
    normalized = path_str.strip()
    if normalized.startswith("/static/"):
        rel = normalized[len("/static/"):]
        parts = rel.split("/", 1)
        if len(parts) == 2 and parts[0] in _STATIC_STORAGE_MAP:
            return Path("storage") / _STATIC_STORAGE_MAP[parts[0]] / parts[1]
        return Path("storage") / rel
    if normalized.startswith("/storage/"):
        return Path("storage") / normalized[len("/storage/"):]
    return Path(normalized)


def _authorize_private_media(request: Request, token: Optional[str], video: Video, db: Session) -> None:
    """Authorize private video/supercut requests via Authorization header or query token."""
    raw_token = token
    if not raw_token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            raw_token = auth_header[7:].strip()
    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication required for private videos")

    payload = verify_access_token(raw_token)
    email = payload.get("sub")
    if not email:
        raise HTTPException(status_code=401, detail="Could not validate credentials")

    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    if video.uploaded_by != user.id and user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Not authorized to access this private video")


@router.get("/{video_id}/stream")
def stream_video(
    video_id: str,
    request: Request,
    token: Optional[str] = Query(None),
):
    """
    Stream the original video file.

    **Access Control:**
    - Public videos: accessible to all (no auth required)
    - Private videos: owner or ADMIN only

    Note: Database session is managed manually to prevent connection
    timeout during long video streams.
    """
    # Manually manage DB session to close before streaming
    from database.config import SessionLocal
    db = SessionLocal()

    try:
        video = db.query(Video).filter(Video.id == video_id,
                                       Video.deleted_at.is_(None)).first()

        if not video:
            raise HTTPException(status_code=404, detail="Video not found")

        if video.visibility == VideoVisibility.PRIVATE.value:
            _authorize_private_media(request, token, video, db)

        # Extract needed data before closing session
        file_path_str = video.file_path
        video_title = video.title
    finally:
        db.close()

    # Remote storage URL (e.g., GCS public URL)
    if file_path_str.startswith("http://") or file_path_str.startswith("https://"):
        return RedirectResponse(url=file_path_str, status_code=307)

    # Now stream local file with DB connection closed
    file_path = _resolve_local_media_path(file_path_str)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found")

    return FileResponse(
        path=str(file_path),
        media_type="video/mp4",
        filename=f"{video_title}.mp4",
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        }
    )


@router.get("/{video_id}/supercut")
def stream_supercut(
    video_id: str,
    request: Request,
    kind: str = Query("highlights", description="Which reel to stream: highlights (combined), boundaries (4s/6s), or wickets"),
    download: bool = Query(False, description="When true, forces attachment download via Content-Disposition"),
    token: Optional[str] = Query(None, description="Optional JWT token for private video download links"),
):
    """
    Stream or download a generated highlight reel video.

    **Access Control:**
    - Public videos: accessible to all (no auth required)
    - Private videos: owner or ADMIN only (via Bearer header or ?token=)
    """
    if kind not in ("highlights", "boundaries", "wickets"):
        raise HTTPException(status_code=400, detail="kind must be one of: highlights, boundaries, wickets")

    # Manually manage DB session to close before streaming
    from database.config import SessionLocal
    db = SessionLocal()

    try:
        video = db.query(Video).filter(Video.id == video_id,
                                       Video.deleted_at.is_(None)).first()

        if not video:
            raise HTTPException(status_code=404, detail="Video not found")

        if video.visibility == VideoVisibility.PRIVATE.value:
            _authorize_private_media(request, token, video, db)

        reel_path_by_kind = {
            "highlights": video.highlight_job.supercut_path if video.highlight_job else None,
            "boundaries": video.highlight_job.boundaries_supercut_path if video.highlight_job else None,
            "wickets": video.highlight_job.wickets_supercut_path if video.highlight_job else None,
        }
        supercut_path_str = reel_path_by_kind[kind]

        if not supercut_path_str:
            raise HTTPException(
                status_code=404, detail=f"'{kind}' reel not available for this video.")

        # Extract needed data before closing session
        video_title = video.title
    finally:
        db.close()

    # Remote storage URL (e.g., GCS public URL)
    if supercut_path_str.startswith("http://") or supercut_path_str.startswith("https://"):
        return RedirectResponse(url=supercut_path_str, status_code=307)

    # Resolve /static/highlights/... or /storage/... to local filesystem path
    supercut_path = _resolve_local_media_path(supercut_path_str)
    if not supercut_path.exists():
        raise HTTPException(
            status_code=404, detail="Supercut file not found on disk")

    safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", video_title or "video").strip("_") or video_id
    download_filename = f"{safe_title}_{kind}.mp4"
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    if download:
        return FileResponse(
            path=str(supercut_path),
            media_type="video/mp4",
            filename=download_filename,
            headers=headers,
        )

    return FileResponse(
        path=str(supercut_path),
        media_type="video/mp4",
        headers=headers,
    )


@router.get("/{video_id}/events", response_model=VideoEventsResponse)
def get_video_events(
    video_id: str,
    event_type: Optional[str] = Query(
        None, description="Filter by event type: FOUR, SIX, WICKET"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """
    Get highlight events for a video with optional filtering.

    **Filters:**
    - `event_type=FOUR`: Show only fours
    - `event_type=SIX`: Show only sixes
    - `event_type=WICKET`: Show only wickets

    **Access Control:**
    - Public videos: accessible to all (no auth required)
    - Private videos: owner or ADMIN only
    """
    video = db.query(Video).filter(Video.id == video_id,
                                   Video.deleted_at.is_(None)).first()

    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    # Check access - public videos are accessible to everyone
    if video.visibility == VideoVisibility.PRIVATE.value:
        if not current_user:
            raise HTTPException(
                status_code=401, detail="Authentication required for private videos")
        if video.uploaded_by != current_user.id and current_user.role != "ADMIN":
            raise HTTPException(status_code=403, detail="Access denied")

    # Query events
    query = db.query(HighlightEvent).filter(
        HighlightEvent.video_id == video_id)

    if event_type:
        event_type = event_type.upper()
        if event_type not in ["FOUR", "SIX", "WICKET"]:
            raise HTTPException(
                status_code=400, detail="Invalid event_type. Use: FOUR, SIX, WICKET")
        query = query.filter(HighlightEvent.event_type == event_type)

    events = query.order_by(HighlightEvent.timestamp_seconds).all()

    return VideoEventsResponse(
        video_id=video_id,
        events=[HighlightEventResponse(
            id=e.id,
            event_type=e.event_type,
            timestamp_seconds=e.timestamp_seconds,
            score_before=e.score_before,
            score_after=e.score_after,
            overs=e.overs,
            clip_path=e.clip_path,
            clip_duration_seconds=e.clip_duration_seconds,
        ) for e in events],
        total=len(events),
        filter_applied=event_type,
    )


@router.post("/{video_id}/publish", response_model=VideoResponse)
def publish_video(
    video_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(["COACH", "ADMIN"])),
):
    """
    Publish a private video to the public library.
    
    **Access Control:**
    - COACH (Premium): can publish on their own
    - ADMIN: can publish any video
    """
    query = db.query(Video).filter(
        Video.id == video_id,
        Video.deleted_at.is_(None),
    )

    if current_user.role != "ADMIN":
        query = query.filter(Video.uploaded_by == current_user.id)

    video = query.first()
    
    if not video:
        raise HTTPException(
            status_code=404, detail="Video not found or access denied")

    if video.visibility == VideoVisibility.PUBLIC.value:
        raise HTTPException(status_code=400, detail="Video is already public")

    if video.status != VideoStatus.COMPLETED.value:
        raise HTTPException(
            status_code=400, detail="Only processed videos can be published")

    video.visibility = VideoVisibility.PUBLIC.value
    db.commit()
    db.refresh(video)

    logger.info(f"Video published: {video.id} by {current_user.email}")

    return VideoResponse(
        id=video.id,
        title=video.title,
        description=video.description,
        duration_seconds=video.duration_seconds,
        match_date=video.match_date,
        teams=video.teams,
        venue=video.venue,
        visibility=video.visibility,
        status=video.status,
        total_events=video.total_events or 0,
        total_fours=video.total_fours or 0,
        total_sixes=video.total_sixes or 0,
        total_wickets=video.total_wickets or 0,
        uploaded_by=video.uploaded_by,
        created_at=video.created_at,
    )


@router.delete("/{video_id}", status_code=204)
def delete_video(
    video_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Soft delete a video, cancelling any active OCR job and removing local files.

    **Access Control:**
    - Users can delete their own private videos
    - ADMIN can delete any video
    """
    video = db.query(Video).filter(Video.id == video_id,
                                   Video.deleted_at.is_(None)).first()

    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    # Check permission
    if video.uploaded_by != current_user.id and current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Access denied")

    from services.ocr_task import cleanup_local_video_artifacts, request_job_cancellation

    job = db.query(HighlightJob).filter(HighlightJob.video_id == video_id).first()
    if job and job.status in (VideoStatus.PENDING.value, VideoStatus.PROCESSING.value):
        request_job_cancellation(video_id)
        job.status = VideoStatus.CANCELLED.value
        job.error_message = "Video deleted by user"
        job.completed_at = datetime.utcnow()
        video.status = VideoStatus.CANCELLED.value

    cleanup_local_video_artifacts(
        video_id,
        source_video_path=video.file_path,
        remove_highlights=True,
    )

    # Soft delete
    video.deleted_at = datetime.utcnow()
    db.commit()

    logger.info(f"Video deleted: {video.id} by {current_user.email}")

    return None


# ============ LEGACY: Existing Processing Endpoints ============
logger = logging.getLogger(__name__)


class VideoProcessRequest(BaseModel):
    """Request model for video processing."""

    video_url: HttpUrl
    match_id: str  # Required: Match ID from Cricsheet, Sportmonks, etc.
    # cricsheet (FREE), sportmonks, cricapi, rapidapi, espncricinfo
    data_source: str = "cricsheet"
    merge_threshold: float = 10.0


class VideoProcessResponse(BaseModel):
    """Response model for video processing."""

    job_id: str
    status: str
    message: str


class HighlightClip(BaseModel):
    """Model for a highlight clip."""

    filename: str
    duration: float
    event_types: List[str]
    start_time: float
    end_time: float


class HighlightsResponse(BaseModel):
    """Response model for generated highlights."""

    video_id: str
    total_clips: int
    clips: List[HighlightClip]


def process_video_task(
    job_id: str,
    video_url: str,
    match_id: str,
    data_source: str,
    merge_threshold: float,
    user_id: int,
):
    """Background task for processing video and generating highlights."""
    from database.config import get_db
    from database.models.session import ProcessingJob, JobStatus
    from datetime import datetime

    # Import engine functions
    download_video, fetch_match_data, generate_highlights, create_highlight_reel = get_engine_functions()

    db = next(get_db())

    try:
        logger.info(
            f"Starting video processing job {job_id} for user {user_id}: {video_url}")

        # Update job status to processing
        job = db.query(ProcessingJob).filter(
            ProcessingJob.job_id == job_id).first()
        if job:
            job.status = JobStatus.PROCESSING
            job.started_at = datetime.utcnow()
            db.commit()

        # Step 1: Download video
        logger.info(f"[Job {job_id}] Step 1/3: Downloading video...")
        video_info = download_video(video_url, settings.STORAGE_RAW_PATH)
        video_id = video_info["video_id"]
        logger.info(f"[Job {job_id}] Downloaded video: {video_id}")

        # Step 2: Fetch match data from API (NO MOCK DATA)
        logger.info(
            f"[Job {job_id}] Step 2/3: Fetching ball-by-ball data from {data_source}...")
        events = fetch_match_data(match_id, source=data_source)

        if not events:
            raise ValueError(
                f"No events found for match_id '{match_id}' from source '{data_source}'. "
                f"Please verify the match ID is correct. "
                f"For Cricsheet: Browse https://cricsheet.org/matches/ for available matches."
            )

        logger.info(
            f"[Job {job_id}] Fetched {len(events)} events from {data_source}")

        # Step 3: Generate highlights
        logger.info(f"[Job {job_id}] Step 3/3: Generating highlight clips...")
        clips = generate_highlights(
            video_id=video_id,
            events=events,
            raw_folder=settings.STORAGE_RAW_PATH,
            output_folder=settings.STORAGE_TRIMMED_PATH,
            merge_threshold=merge_threshold,
        )

        logger.info(
            f"[Job {job_id}] Generated {len(clips)} clips for video {video_id}")

        # Update database with success status
        if job:
            job.status = JobStatus.COMPLETED
            job.completed_at = datetime.utcnow()
            job.video_id = video_id
            job.total_clips = len(clips)
            job.total_events = len(events)
            job.result_data = {
                "clips": clips,
                "events": len(events),
                "data_source": data_source,
                "match_id": match_id
            }
            db.commit()
            logger.info(f"[Job {job_id}] Completed successfully")

    except Exception as e:
        logger.error(
            f"[Job {job_id}] Error processing video: {str(e)}", exc_info=True)

        # Update database with error status
        if job:
            job.status = JobStatus.FAILED
            job.completed_at = datetime.utcnow()
            job.error_message = str(e)
            db.commit()
            logger.error(f"[Job {job_id}] Failed with error: {str(e)}")

    finally:
        db.close()


@router.post("/process", response_model=VideoProcessResponse)
async def process_video(
    request: VideoProcessRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """
    Process a video to generate highlights.
    Workflow:
    1. Downloads video from URL
    2. Fetches ball-by-ball data from specified API source
    3. Generates highlight clips with intelligent merging
    4. Returns job ID for tracking progress
    """
    try:
        # Generate job ID
        import uuid

        job_id = str(uuid.uuid4())

        # Create job record in database
        from database.config import get_db
        from database.models.session import ProcessingJob, JobStatus
        from datetime import datetime

        db = next(get_db())
        job = ProcessingJob(
            job_id=job_id,
            user_id=current_user.id,
            video_url=str(request.video_url),
            match_id=request.match_id,
            data_source=request.data_source,
            status=JobStatus.QUEUED,
            created_at=datetime.utcnow()
        )
        db.add(job)
        db.commit()
        db.close()

        # Add background task
        background_tasks.add_task(
            process_video_task,
            job_id,
            str(request.video_url),
            request.match_id,
            request.data_source,
            request.merge_threshold,
            current_user.id,
        )

        logger.info(
            f"Queued video processing job {job_id} for user {current_user.id}")

        return VideoProcessResponse(
            job_id=job_id,
            status="queued",
            message="Video processing started. Check status using the job ID.",
        )

    except Exception as e:
        logger.error(
            f"Error queuing video processing: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/highlights/{video_id}", response_model=HighlightsResponse)
async def get_highlights(video_id: str, current_user: User = Depends(get_current_user)):
    """
    Get generated highlights for a video.
    Returns list of clips with metadata.
    """
    try:
        import json
        from pathlib import Path

        manifest_path = (
            Path(settings.STORAGE_TRIMMED_PATH) / f"{video_id}_manifest.json"
        )

        if not manifest_path.exists():
            raise HTTPException(status_code=404, detail="Highlights not found")

        with open(manifest_path, "r") as f:
            data = json.load(f)

        return HighlightsResponse(**data)

    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Highlights not found")
    except Exception as e:
        logger.error(f"Error fetching highlights: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status/{job_id}")
async def get_job_status(job_id: str, current_user: User = Depends(get_current_user)):
    """
    Get the status of a video processing job.
    Returns job status and progress information.
    """
    from database.config import get_db
    from database.models.session import ProcessingJob

    db = next(get_db())

    try:
        job = db.query(ProcessingJob).filter(
            ProcessingJob.job_id == job_id).first()

        if not job:
            raise HTTPException(
                status_code=404, detail=f"Job {job_id} not found")

        # Verify user owns this job
        if job.user_id != current_user.id:
            raise HTTPException(
                status_code=403, detail="Access denied to this job")

        response = {
            "job_id": job.job_id,
            "status": job.status.value,
            "video_url": job.video_url,
            "match_id": job.match_id,
            "data_source": job.data_source,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        }

        # Add additional fields based on status
        if job.status.value == "completed":
            response["video_id"] = job.video_id
            response["total_clips"] = job.total_clips
            response["total_events"] = job.total_events
            response["result_data"] = job.result_data
            response["message"] = f"Processing complete! Generated {job.total_clips} clips from {job.total_events} events."
        elif job.status.value == "failed":
            response["error_message"] = job.error_message
            response["message"] = f"Processing failed: {job.error_message}"
        elif job.status.value == "processing":
            response["message"] = "Video is currently being processed..."
        else:  # queued
            response["message"] = "Job is queued and will start processing soon."

        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching job status: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.close()


@router.post("/create-reel")
async def create_reel(
    video_id: str,
    events: List[dict],
    merge_threshold: float = 10.0,
    current_user: User = Depends(get_current_user),
):
    """
    Create a single consolidated highlight reel from events.
    - video_id: Video ID (must exist in storage/raw/)
    - events: List of event dicts with 'time' and 'type' keys
    - merge_threshold: Merge events within this many seconds (default: 10.0)
    Returns path to the generated highlight reel.
    """
    try:
        from pathlib import Path

        # Import engine functions
        _, _, _, create_highlight_reel = get_engine_functions()

        # Construct video path
        video_path = Path(settings.STORAGE_RAW_PATH) / f"{video_id}.mp4"

        if not video_path.exists():
            raise HTTPException(
                status_code=404,
                detail=f"Video not found: {video_id}. Please upload/process the video first.",
            )

        logger.info(
            f"Creating highlight reel for video {video_id} with {len(events)} events"
        )

        # Create the highlight reel
        reel_path = create_highlight_reel(
            video_path=str(video_path), events=events, merge_threshold=merge_threshold
        )

        reel_file = Path(reel_path)
        file_size_mb = reel_file.stat().st_size / (1024 * 1024)

        return {
            "success": True,
            "video_id": video_id,
            "reel_path": str(reel_path),
            "file_size_mb": round(file_size_mb, 2),
            "total_events": len(events),
            "message": "Highlight reel created successfully",
        }

    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating highlight reel: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
