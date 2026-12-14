from services.subscription_expiry import register_expiry_endpoint
from dotenv import load_dotenv
from api.routes.coach_content import router as coach_content_router
from api.routes.academy import router as academy_router
from api.routes.coach_inbox import router as coach_inbox_router
from api.routes.dashboard import router as dashboard_router
from api.routes.annotations import router as annotations_router
from api.routes.scouting import router as scouting_router
from api.routes.profile import router as profile_router
from api.routes.benchmarks import router as benchmarks_router
from api.routes.chat import router as chat_router
from api.routes.report import router as report_router
from api.routes.usage import billing_router as usage_billing_router
from api.routes.usage import internal_router as usage_internal_router
from api.routes import admin as admin_users
from api.routes.admin_plans import router as admin_plans_router
from api.routes.razorpay_webhook import router as razorpay_webhook_router
from services.usage_reset import register_usage_reset_endpoint
from api.routes import subscription
from api.routes import match, notification
from api.routes import auth, videos, player_videos, jobs, requests, player_stats, bowling, BOWLING_AVAILABLE, batting, BATTING_AVAILABLE, submissions, SUBMISSIONS_AVAILABLE, storage, GCS_AVAILABLE, worker, WORKER_AVAILABLE, admin_coaches
from database.models import (
    User, UserSession,
    Video, HighlightEvent, HighlightJob, MatchRequest, UserVote,
    BattingAnalysis,
    VideoSubmission,
    VideoAnnotation, CoachPlayer, PlayerSubmission, AcademyBranding,
    AdminAuditLog,
    Message,
    Match,
)
import logging
import os
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager
from pathlib import Path
from sqlalchemy import text
from database.crud import bowling
from database.config import SessionLocal, engine, Base

# Import all models to ensure they're registered with SQLAlchemy
from database.models import (
    User, UserSession, ProcessingJob,
    Video, HighlightEvent, HighlightJob, MatchRequest, UserVote,
    BattingAnalysis,
    VideoSubmission,
    Message,
    Transaction,
    Review,
)
from database.models.coach_content import CoachContent
from database.models.coach_session import CoachTrainingSession
from database.models.coach_availability import CoachAvailability
from database.models.coach_training_plan import CoachTrainingPlan

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


def _ensure_users_schema(db_session) -> None:
    """Patch legacy users schema for both PostgreSQL and SQLite."""
    try:
        dialect = db_session.bind.dialect.name if db_session.bind is not None else ""

        if dialect == "sqlite":
            # SQLite support for ADD COLUMN IF NOT EXISTS depends on engine version.
            # Use PRAGMA + plain ADD COLUMN for broad compatibility.
            cols = db_session.execute(text("PRAGMA table_info(users)")).fetchall()
            existing = {str(c[1]).lower() for c in cols}

            if "subscription_plan" not in existing:
                db_session.execute(text("ALTER TABLE users ADD COLUMN subscription_plan VARCHAR(50) DEFAULT 'BASIC'"))
            if "coach_status" not in existing:
                db_session.execute(
                    text("ALTER TABLE users ADD COLUMN coach_status VARCHAR(20) DEFAULT 'pending'"))
            if "coach_document_url" not in existing:
                db_session.execute(text("ALTER TABLE users ADD COLUMN coach_document_url TEXT"))
            if "stripe_customer_id" not in existing:
                db_session.execute(text("ALTER TABLE users ADD COLUMN stripe_customer_id VARCHAR(255)"))
            if "date_of_birth" not in existing:
                db_session.execute(text("ALTER TABLE users ADD COLUMN date_of_birth VARCHAR(10)"))
            if "years_of_experience" not in existing:
                db_session.execute(text("ALTER TABLE users ADD COLUMN years_of_experience INTEGER"))
        else:
            # Safe on Postgres and no-ops when columns already exist.
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_plan VARCHAR(50) DEFAULT 'BASIC'"))
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS coach_status VARCHAR(20) DEFAULT 'pending'"))
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS coach_document_url TEXT"))
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS stripe_customer_id VARCHAR(255)"))
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS date_of_birth VARCHAR(10)"))
            db_session.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS years_of_experience INTEGER"))

        db_session.execute(text("UPDATE users SET subscription_plan = 'BASIC' WHERE subscription_plan IS NULL"))
        db_session.commit()
        logger.info("Users schema patch check completed.")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning("Users schema patch skipped/failed: %s", patch_err)


_LEGACY_PLAN_KEY_MAP = {
    "bronze": "bronze", "silver": "silver", "gold": "gold",
    "coach_basic": "coach_basic", "coach_platinum": "coach_platinum",
    # Older tier names that may still be stored on existing subscription rows.
    "free": "bronze", "basic": "silver", "platinum": "gold",
    "coach_free": "coach_basic", "coach_starter": "coach_platinum",
    "coach_pro": "coach_platinum", "academy": "coach_platinum",
    "basic_90d": "silver", "platinum_180d": "gold",
    "coach_starter_180d": "coach_platinum", "coach_pro_365d": "coach_platinum",
    "academy_365d": "coach_platinum",
}


def _ensure_entitlement_tables(db_session) -> None:
    """
    Rebuild the dynamic-engine tables when a legacy `plans` table (the old
    pre-plan_config table, which lacks a `key` column) shadows the new schema.

    Base.metadata.create_all skips tables that already exist, so a stale `plans`
    table leaves the Plan model mapped to the wrong columns.  Detect that and
    drop+recreate the four engine tables with the correct schema.  Runs BEFORE
    seeding.
    """
    try:
        from sqlalchemy import inspect as sa_inspect
        engine = db_session.bind
        inspector = sa_inspect(engine)
        tables = set(inspector.get_table_names())

        if "plans" not in tables:
            return  # create_all already made the correct table
        cols = {c["name"] for c in inspector.get_columns("plans")}
        if "key" in cols:
            return  # already the new schema

        dialect = engine.dialect.name
        cascade = "" if dialect == "sqlite" else " CASCADE"
        # Drop child→parent so SQLite (no CASCADE) is also satisfied.
        for tbl in ("plan_entitlements", "feature_usage", "features", "plans"):
            db_session.execute(text(f"DROP TABLE IF EXISTS {tbl}{cascade}"))
        db_session.commit()

        from database.models.plan import Plan
        from database.models.feature import Feature
        from database.models.plan_entitlement import PlanEntitlement
        from database.models.feature_usage import FeatureUsage
        Base.metadata.create_all(
            bind=engine,
            tables=[Plan.__table__, Feature.__table__, PlanEntitlement.__table__, FeatureUsage.__table__],
        )
        logger.info("Rebuilt dynamic entitlement tables (replaced legacy 'plans' table).")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning("Entitlement table rebuild skipped/failed: %s", patch_err)


def _ensure_subscriptions_schema(db_session) -> None:
    """
    Patch the subscriptions table for the dynamic entitlement engine on existing
    databases (create_all does not ALTER pre-existing tables):
      • widen role to VARCHAR(50) and drop any stale role CHECK so admin-created
        plan keys fit and aren't constrained to the old tier list,
      • add the plan_id column + supporting indexes,
      • backfill plan_id from the (already-seeded) plans by plan_key / role.

    Must run AFTER _ensure_plans_and_features so the plans rows exist for backfill.
    """
    try:
        dialect = db_session.bind.dialect.name if db_session.bind is not None else ""

        if dialect == "sqlite":
            cols = db_session.execute(text("PRAGMA table_info(subscriptions)")).fetchall()
            existing = {str(c[1]).lower() for c in cols}
            if "plan_id" not in existing:
                db_session.execute(text("ALTER TABLE subscriptions ADD COLUMN plan_id INTEGER"))
        else:
            # Postgres: widen role, drop any CHECK referencing role, add plan_id + indexes.
            db_session.execute(text("ALTER TABLE subscriptions ALTER COLUMN role TYPE VARCHAR(50)"))
            db_session.execute(text("ALTER TABLE subscriptions ALTER COLUMN plan_key TYPE VARCHAR(50)"))
            db_session.execute(text(
                "DO $$ DECLARE r record; BEGIN "
                "FOR r IN SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'subscriptions'::regclass AND contype = 'c' "
                "AND pg_get_constraintdef(oid) ILIKE '%role%' "
                "LOOP EXECUTE 'ALTER TABLE subscriptions DROP CONSTRAINT ' || quote_ident(r.conname); END LOOP; "
                "END $$;"
            ))
            db_session.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS plan_id INTEGER"))
            db_session.execute(text("CREATE INDEX IF NOT EXISTS ix_subscriptions_plan_id ON subscriptions (plan_id)"))
            db_session.execute(text("CREATE INDEX IF NOT EXISTS ix_subscriptions_user_status ON subscriptions (user_id, status)"))
        db_session.commit()

        # Backfill plan_id from the seeded plans (idempotent — only fills NULLs).
        for legacy_key, new_key in _LEGACY_PLAN_KEY_MAP.items():
            db_session.execute(
                text(
                    "UPDATE subscriptions SET plan_id = (SELECT id FROM plans WHERE key = :nk) "
                    "WHERE plan_id IS NULL AND (plan_key = :lk OR role = :lk)"
                ),
                {"nk": new_key, "lk": legacy_key},
            )
        db_session.commit()
        logger.info("Subscriptions schema patch check completed.")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning("Subscriptions schema patch skipped/failed: %s", patch_err)


def _ensure_videos_schema(db_session) -> None:
    """Patch legacy videos schema for large file uploads."""
    try:
        dialect = db_session.bind.dialect.name if db_session.bind is not None else ""
        if dialect != "sqlite":
            # Prevent overflow for files larger than 2GB.
            db_session.execute(
                text("ALTER TABLE videos ALTER COLUMN file_size_bytes TYPE BIGINT"))
            db_session.commit()
            logger.info("Videos schema patch check completed.")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning("Videos schema patch skipped/failed: %s", patch_err)


def _ensure_submission_status_enum(db_session) -> None:
    """Ensure legacy PostgreSQL enum includes UPLOADING and ACCEPTED status values."""
    try:
        dialect = db_session.bind.dialect.name if db_session.bind is not None else ""
        if dialect != "sqlite":
            db_session.execute(
                text("ALTER TYPE submissionstatus ADD VALUE IF NOT EXISTS 'UPLOADING'")
            )
            db_session.execute(
                text("ALTER TYPE submissionstatus ADD VALUE IF NOT EXISTS 'ACCEPTED'")
            )
            db_session.commit()
            logger.info("Submission status enum patch check completed.")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning(
            "Submission status enum patch skipped/failed: %s", patch_err)


def _ensure_plans_and_features(db_session) -> None:
    """
    Seed/sync the dynamic entitlement catalog (plans, features, entitlements)
    from config/default_entitlements.py.  Idempotent; admin-created plans and
    features are never touched.
    """
    try:
        from scripts.seed_entitlements import sync_entitlement_catalog
        sync_entitlement_catalog(db_session)
        logger.info("Entitlement catalog ensured.")
    except Exception as patch_err:
        db_session.rollback()
        logger.warning("Entitlement catalog seed skipped/failed: %s", patch_err)


# Ensure storage directories exist (skip on Cloud Run — ephemeral, uses /tmp/)
_CLOUD_RUN = os.getenv("CLOUD_RUN", "").lower() in ("1", "true", "yes")
if not _CLOUD_RUN:
    STORAGE_DIRS = [
        "storage/uploads",
        "storage/raw",
        "storage/trimmed",
        "storage/highlight",
        "storage/reports",
        "storage/bowling_videos",
        "storage/batting_videos",
        "storage/submissions",
        "storage/submission_videos",
        "storage/temp_frames",
        "storage/coach_documents",
        "storage/coach_intro_videos",
        "storage/profile_images",
        "storage/coach_content",
    ]
    for dir_path in STORAGE_DIRS:
        Path(dir_path).mkdir(parents=True, exist_ok=True)


def _ensure_coach_tables(db_session) -> None:
    """Create coach-related tables if they don't exist and patch missing columns."""
    try:
        Base.metadata.create_all(bind=db_session.bind)
        # Patch missing columns on coach_content (table may exist from older schema)
        dialect = db_session.bind.dialect.name if db_session.bind is not None else ""
        if dialect == "sqlite":
            cols = db_session.execute(text("PRAGMA table_info(coach_content)")).fetchall()
            existing = {str(c[1]).lower() for c in cols}
            if "views" not in existing:
                db_session.execute(text("ALTER TABLE coach_content ADD COLUMN views INTEGER DEFAULT 0"))
            if "file_size" not in existing:
                db_session.execute(text("ALTER TABLE coach_content ADD COLUMN file_size VARCHAR(50)"))
        else:
            db_session.execute(text("ALTER TABLE coach_content ADD COLUMN IF NOT EXISTS views INTEGER DEFAULT 0"))
            db_session.execute(text("ALTER TABLE coach_content ADD COLUMN IF NOT EXISTS file_size VARCHAR(50)"))
        db_session.execute(text("UPDATE coach_content SET views = 0 WHERE views IS NULL"))
        db_session.commit()
        logger.info("Coach tables ensured.")
    except Exception as e:
        db_session.rollback()
        logger.warning("Coach tables patch skipped/failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler - startup and shutdown events."""
    try:
        logger.info("Starting Cricket Highlight Platform API...")

        # Check database connection
        logger.info("Checking database connection...")
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        logger.info("Database connection successful.")

        # Create tables if they don't exist (dev mode)
        logger.info("Ensuring database tables exist...")
        Base.metadata.create_all(bind=engine)

        # Patch legacy schema drift (Cloud SQL instances created before new auth fields).
        _ensure_users_schema(db)
        _ensure_videos_schema(db)
        _ensure_submission_status_enum(db)
        _ensure_coach_tables(db)
        _ensure_entitlement_tables(db)
        _ensure_plans_and_features(db)
        _ensure_subscriptions_schema(db)
        logger.info("Database tables ready.")

        db.close()
    except Exception as e:
        logger.error(f"Startup failed: {e}")
        raise

    yield

    logger.info("Shutting down Cricket Highlight Platform API...")


app = FastAPI(
    title="Cricket Highlight Platform API",
    description="""
## Cricket Highlight Generator - SaaS Platform

A platform for automated cricket highlight generation using OCR-based event detection.
""",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS middleware for frontend
# Get allowed origins from environment or use defaults for local dev
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "").split(",")
if not ALLOWED_ORIGINS or ALLOWED_ORIGINS == [""]:
    # Default origins for local development + production deployments
    ALLOWED_ORIGINS = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://localhost:8000",
        "https://sports-teal-two.vercel.app",  # Vercel production frontend
        "https://sports-l8at.vercel.app",        # Fork deployment
    ]
    # Append additional production frontend URL from env if set
    _frontend = os.getenv("FRONTEND_URL", "").strip()
    if _frontend and _frontend not in ALLOWED_ORIGINS:
        ALLOWED_ORIGINS.append(_frontend)
else:
    # Clean up any whitespace from env var
    ALLOWED_ORIGINS = [origin.strip()
                       for origin in ALLOWED_ORIGINS if origin.strip()]

logger.info(f"CORS allowed origins: {ALLOWED_ORIGINS}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"https://sports-.*-almanets-projects-17904779\.vercel\.app",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=3600,  # Cache preflight requests for 1 hour
)

# Mount static files for video/clip serving (skip on Cloud Run — served from GCS)
if not _CLOUD_RUN:
    app.mount("/static/uploads", StaticFiles(directory="storage/uploads"), name="uploads")
    app.mount("/static/clips", StaticFiles(directory="storage/trimmed"), name="clips")
    app.mount("/static/highlights", StaticFiles(directory="storage/highlight"), name="highlights")
    app.mount("/static/reports", StaticFiles(directory="storage/reports"), name="reports")
    app.mount("/static/bowling_videos", StaticFiles(directory="storage/bowling_videos"), name="bowling_videos")
    app.mount("/static/batting_videos", StaticFiles(directory="storage/batting_videos"), name="batting_videos")
    app.mount("/static/submissions", StaticFiles(directory="storage/submissions"), name="submissions")
    app.mount("/static/submission_videos", StaticFiles(directory="storage/submission_videos"), name="submission_videos")
    app.mount("/static/temp_frames", StaticFiles(directory="storage/temp_frames"), name="temp_frames")
    app.mount("/static/coach_documents", StaticFiles(directory="storage/coach_documents"), name="coach_documents")
    app.mount("/static/coach_intro_videos", StaticFiles(directory="storage/coach_intro_videos"), name="coach_intro_videos")
    app.mount("/static/profile_images", StaticFiles(directory="storage/profile_images"), name="profile_images")
    app.mount("/static/coach_content", StaticFiles(directory="storage/coach_content"), name="coach_content")


# Health Check Endpoints 
@app.get("/", tags=["health"])
def read_root():
    """Root endpoint - API info."""
    return {
        "name": "Cricket Highlight Platform API",
        "version": "2.0.0",
        "docs": "/docs",
        "health": "/api/v1/health",
    }


@app.get("/health", tags=["health"])
@app.get("/api/v1/health", tags=["health"])
def health_check():
    """Health check endpoint."""
    import os, re
    gemini_keys_found = 0
    gemini_keys_rejected = 0
    for env_name in [f"GEMINI_API_KEY_{i}" for i in range(1, 6)] + ["GEMINI_API_KEY", "GOOGLE_GEMINI_API_KEY", "GOOGLE_API_KEY"]:
        val = os.getenv(env_name)
        if not val:
            continue
        key = val.strip()
        if re.fullmatch(r"(AIza[A-Za-z0-9_-]{20,}|AQ\.[A-Za-z0-9_\-+/=]{20,})", key):
            gemini_keys_found += 1
        else:
            gemini_keys_rejected += 1
    return {
        "status": "ok",
        "service": "cricket-highlight-api",
        "gemini_keys_loaded": gemini_keys_found,
        "gemini_keys_rejected": gemini_keys_rejected,
        "gemini_ready": gemini_keys_found > 0,
    }


@app.get("/api/v1/db-health", tags=["health"])
def db_health_check():
    """Database health check."""
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        db.close()
        return {"status": "ok", "database": "connected"}
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return {"status": "error", "database": "disconnected", "detail": str(e)}


# Include API Routers
# Include API Routers 
from api.routes import (
    auth, videos, jobs, requests, player_stats, 
    bowling, BOWLING_AVAILABLE, 
    batting, BATTING_AVAILABLE, 
    submissions, SUBMISSIONS_AVAILABLE, 
    storage, GCS_AVAILABLE, 
    worker, WORKER_AVAILABLE, 
    admin_coaches,
    messages, MESSAGES_AVAILABLE,
    analytics, ANALYTICS_AVAILABLE,
    performance, notification, match
)
from api.routes import subscription, sessions
try:
    from api.routes import earnings, reviews
    EARNINGS_AVAILABLE = True
    REVIEWS_AVAILABLE = True
except ImportError:
    EARNINGS_AVAILABLE = False
    REVIEWS_AVAILABLE = False

# Authentication routes
app.include_router(auth.router, prefix="/api/v1", tags=["authentication"])

# Match routes
app.include_router(match.router, prefix="/api/v1", tags=["matches"])

# Admin routes
app.include_router(admin_coaches.router, prefix="/api/v1", tags=["admin"])
app.include_router(subscription.router, prefix="/api/v1", tags=["subscriptions"])
app.include_router(sessions.router, prefix="/api/v1", tags=["sessions"])

# Coach Content routes
try:
    from api.routes import coach_content
    app.include_router(coach_content.router, prefix="/api/v1/coach", tags=["coach-content"])
    logger.info("Coach content feature enabled")
except ImportError:
    logger.warning("Coach content feature disabled")

# Messages routes
if messages is not None and MESSAGES_AVAILABLE:
    app.include_router(messages.router, prefix="/api/v1", tags=["messages"])
    logger.info("Messages feature enabled")
else:
    logger.warning("Messages feature disabled")

# Analytics routes
if analytics is not None and ANALYTICS_AVAILABLE:
    app.include_router(analytics.router, prefix="/api/v1", tags=["analytics"])
    logger.info("Analytics feature enabled")
else:
    logger.warning("Analytics feature disabled")

# Earnings routes
if EARNINGS_AVAILABLE:
    app.include_router(earnings.router, prefix="/api/v1/coach", tags=["earnings"])
    logger.info("Earnings feature enabled")
else:
    logger.warning("Earnings feature disabled")

# Reviews routes
if REVIEWS_AVAILABLE:
    app.include_router(reviews.router, prefix="/api/v1/coach", tags=["reviews"])
    logger.info("Reviews feature enabled")
else:
    logger.warning("Reviews feature disabled")

app.include_router(admin_users.router, prefix="/api/v1", tags=["admin"])


# Video management routes
app.include_router(videos.router, prefix="/api/v1", tags=["videos"])
app.include_router(player_videos.router, prefix="/api/v1",
                   tags=["player-videos"])

# OCR processing job routes
app.include_router(jobs.router, prefix="/api/v1", tags=["jobs"])

# Match request/voting routes
app.include_router(requests.router, prefix="/api/v1", tags=["requests"])

# Matches and notifications routes
app.include_router(match.router, prefix="/api/v1", tags=["matches"])
app.include_router(notification.router, prefix="/api/v1",
                   tags=["notifications"])

# Player statistics routes (read-only API)
app.include_router(player_stats.router, prefix="/api/v1",
                   tags=["player-stats"])

# Bowling Analysis routes
if BOWLING_AVAILABLE and bowling is not None:
    app.include_router(
        bowling.router, prefix="/api/v1/bowling", tags=["bowling"])
    logger.info("Bowling analysis feature enabled")
else:
    logger.warning(
        "Bowling analysis feature disabled (MediaPipe not available)")

# Batting Analysis routes
if BATTING_AVAILABLE and batting is not None:
    app.include_router(
        batting.router, prefix="/api/v1/batting", tags=["batting"])
    logger.info("Batting analysis feature enabled")
else:
    logger.warning(
        "Batting analysis feature disabled (MediaPipe not available)")

# Submissions routes
if SUBMISSIONS_AVAILABLE and submissions is not None:
    app.include_router(submissions.public_router,
                       prefix="/api/v1", tags=["submissions-public"])
    app.include_router(submissions.router,
                       prefix="/api/v1/submissions", tags=["submissions"])
    logger.info("B2B2C Submissions pipeline enabled")
else:
    logger.warning("Submissions pipeline disabled")

# Cloud Storage (Direct-to-GCS signed URL uploads + local fallback)
if storage is not None:
    app.include_router(storage.router, prefix="/api/v1/storage", tags=["storage"])
    logger.info("Storage routes enabled (GCS=%s)", GCS_AVAILABLE)
else:
    logger.warning("Storage routes disabled")

# Internal Worker endpoint (called by Cloud Tasks, NOT public API)
if WORKER_AVAILABLE and worker is not None:
    app.include_router(
        worker.router, prefix="/internal/worker", tags=["worker"])
    logger.info("Internal worker endpoint enabled")
else:
    logger.warning("Internal worker endpoint disabled")

# Usage tracking — internal callback + user-facing billing dashboard

app.include_router(usage_internal_router,
                   prefix="/internal/usage", tags=["internal"])
app.include_router(usage_billing_router,
                   prefix="/api/v1/billing", tags=["billing"])

# Dynamic entitlement engine — admin control panel + Razorpay webhook
app.include_router(admin_plans_router, prefix="/api/v1", tags=["admin-plans"])
app.include_router(razorpay_webhook_router, prefix="/api/v1", tags=["webhooks"])

# Phase 4 player-facing features

app.include_router(report_router,     prefix="/api/v1", tags=["report"])
app.include_router(chat_router,       prefix="/api/v1", tags=["chat"])
app.include_router(benchmarks_router, prefix="/api/v1", tags=["benchmarks"])
app.include_router(profile_router,    prefix="/api/v1", tags=["profile"])
app.include_router(scouting_router,   prefix="/api/v1", tags=["scouting"])

# Phase 5 coach-facing features

app.include_router(annotations_router, prefix="/api/v1", tags=["annotations"])
app.include_router(dashboard_router,   prefix="/api/v1", tags=["dashboard"])
app.include_router(coach_inbox_router, prefix="/api/v1", tags=["coach-inbox"])
app.include_router(academy_router,     prefix="/api/v1", tags=["academy"])

# New player features — wrapped in try/except so missing deps don't crash startup
try:
    from api.routes.reviews import router as reviews_router
    app.include_router(reviews_router, prefix="/api/v1", tags=["reviews"])
except Exception as e:
    logger.warning("Reviews routes disabled: %s", e)

try:
    from api.routes.gamification import router as gamification_router
    app.include_router(gamification_router,
                       prefix="/api/v1", tags=["gamification"])
except Exception as e:
    logger.warning("Gamification routes disabled: %s", e)

try:
    from api.routes.performance import router as performance_router
    app.include_router(performance_router, prefix="/api/v1",
                       tags=["performance"])
except Exception as e:
    logger.warning("Performance routes disabled: %s", e)

try:
    from api.routes.analytics import router as analytics_router
    app.include_router(analytics_router, prefix="/api/v1", tags=["analytics"])
except Exception as e:
    logger.warning("Analytics routes disabled: %s", e)

# POST /internal/cron/expire-subscriptions
register_expiry_endpoint(app)
# POST /internal/cron/reset-usage
register_usage_reset_endpoint(app)


# Entry Point
if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
