"""
Cricket Highlight Generator - OCR-Based Event Detection

Detects Fours, Sixes, and Wickets by reading on-screen scoreboard using
RapidOCR (onnxruntime backend).  ONNX model weights are loaded from a GCS
bucket at startup when GCS_MODEL_BUCKET is set; otherwise the models bundled
inside the rapidocr-onnxruntime package are used automatically.

Usage:
    python ocr_engine.py --video-path "match.mp4"
    python ocr_engine.py --video-path "match.mp4" --visualize --timestamp 5900
"""

import cv2
import numpy as np
import re
import csv
import json
import logging
import argparse
import subprocess
import os
import math
import uuid
import time
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed

from pathlib import Path
from typing import Iterator, List, Dict, Optional, Tuple
from collections import deque

try:
    from rapidocr_onnxruntime import RapidOCR as _RapidOCR
except ImportError:
    raise ImportError(
        "rapidocr-onnxruntime required. Install with: pip install rapidocr-onnxruntime"
    )

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


class _EasyOCRCompat:
    """
    Thin wrapper around rapidocr_onnxruntime.RapidOCR that exposes the same
    readtext() interface the rest of this module was written against.

    EasyOCR result format (detail=1):
        [(bbox_4pt, text, confidence), ...]
    where bbox_4pt == [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]

    RapidOCR returns the identical layout, so the shim only needs to handle:
      - detail=0 mode (text-only list)
      - allowlist filtering (post-OCR character whitelist)
      - None result when no text is detected
    """

    def __init__(self, engine: _RapidOCR) -> None:
        self._engine = engine

    def readtext(
        self,
        image,
        detail: int = 1,
        paragraph: bool = False,
        allowlist: "str | None" = None,
    ) -> list:
        result, _ = self._engine(image)
        if not result:
            return []

        # Post-OCR allowlist: keep only characters present in the whitelist set
        if allowlist:
            allowed = set(allowlist)
            filtered = []
            for bbox, text, conf in result:
                text = "".join(c for c in text if c in allowed)
                if text.strip():
                    filtered.append((bbox, text, conf))
            result = filtered

        if detail == 0:
            return [text for _, text, _ in result]

        # detail=1: return as (bbox, text, confidence) — matches EasyOCR output
        return [(bbox, text, conf) for bbox, text, conf in result]


def _build_ocr_reader() -> _EasyOCRCompat:
    """Instantiate a RapidOCR engine, optionally loading GCS-hosted ONNX weights."""
    from services.model_loader import get_ocr_model_paths
    det_path, rec_path = get_ocr_model_paths()
    kwargs = {}
    if det_path:
        kwargs["det_model_path"] = det_path
    if rec_path:
        kwargs["rec_model_path"] = rec_path
    engine = _RapidOCR(**kwargs)
    logger.info("RapidOCR (onnxruntime) initialised — det=%s rec=%s",
                det_path or "bundled", rec_path or "bundled")
    return _EasyOCRCompat(engine)

class JobCancelledError(Exception):
    """Raised when an active OCR/highlight job is cancelled by the user."""


def _raise_if_cancelled(cancel_event=None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError("Highlight generation cancelled by user")


# OPTIMIZATION CLASSES - Added for Performance ImprovementS
class VideoPreprocessor:
    """Handles FFmpeg preprocessing: downscaling and FPS reduction."""
    
    @staticmethod
    def preprocess_video(
        input_path: str,
        output_path: str,
        target_height: int = 720,
        target_fps: int = 15,
        trim_start: float = 0.0,
        trim_end: Optional[float] = None,
        cancel_event=None,
    ) -> str:
        """
        Preprocess video using FFmpeg: downscale to 720p and reduce FPS.
        """
        _raise_if_cancelled(cancel_event)
        logger.info(f"Preprocessing video: {target_height}p @ {target_fps}fps")
        start_time = time.time()

        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error']
        if trim_start > 0:
            cmd.extend(['-ss', str(trim_start)])
        cmd.extend(['-i', input_path])
        if trim_end is not None:
            cmd.extend(['-t', str(max(0.0, trim_end - trim_start))])
        cmd.extend([
            '-vf', f'scale=-2:{target_height},fps={target_fps}',
            '-c:v', 'libx264', '-preset', 'fast', '-crf', '23',
            '-an',  # Remove audio (not needed for OCR)
            '-y', output_path
        ])

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                Path(output_path).unlink(missing_ok=True)
                raise JobCancelledError("Highlight generation cancelled during preprocessing")
            time.sleep(0.3)

        if proc.returncode != 0:
            stderr = proc.stderr.read().decode(errors='ignore') if proc.stderr else ""
            logger.error(f"FFmpeg preprocessing failed: {stderr}")
            return input_path  # Fallback to original

        elapsed = time.time() - start_time
        logger.info(f"Preprocessing complete: {elapsed:.1f}s")
        return output_path


class VideoChunker:
    """Split video into logical chunks for parallel processing."""
    
    def __init__(self, chunk_duration_sec: int = 600):
        """
        Args:
            chunk_duration_sec: Duration of each chunk in seconds (default: 600 = 10 minutes)
        """
        self.chunk_duration = chunk_duration_sec
    
    def create_chunks(self, video_path: str, start_time: float = 0.0, end_time: Optional[float] = None) -> List[Dict]:
        """
        Create logical chunks without actual file splitting.

        Args:
            video_path: Path to video file
            start_time: Start time offset (for resuming processing)
            end_time: Optional cutoff — chunks are not created past this point (None = scan to the end)

        Returns:
            List of chunk metadata dicts with start/end times
        """
        duration = self._get_video_duration(video_path)

        if duration is None:
            logger.warning("Could not determine video duration, using single chunk")
            fallback_end = start_time + 3600  # Assume 1 hour
            if end_time is not None:
                fallback_end = min(fallback_end, end_time)
            return [{
                'chunk_id': 0,
                'start_time': start_time,
                'end_time': fallback_end,  # Assume 1 hour
                'video_path': video_path
            }]

        if end_time is not None:
            duration = min(duration, end_time)

        # Calculate chunks with overlap for boundary events
        overlap = 30  # 30 second overlap between chunks
        num_chunks = int(np.ceil((duration - start_time) / self.chunk_duration))
        
        chunks = []
        for i in range(num_chunks):
            chunk_start = start_time + (i * self.chunk_duration)
            chunk_end = min(chunk_start + self.chunk_duration + overlap, duration)
            
            if chunk_start >= duration:
                break
                
            chunks.append({
                'chunk_id': i,
                'start_time': chunk_start,
                'end_time': chunk_end,
                'duration': chunk_end - chunk_start,
                'video_path': video_path
            })
        
        logger.info(f"Split video into {len(chunks)} chunks ({self.chunk_duration}s each)")
        return chunks
    
    @staticmethod
    def _get_video_duration(video_path: str) -> Optional[float]:
        """Get video duration in seconds using FFprobe."""
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            video_path
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode == 0:
                return float(result.stdout.strip())
        except (ValueError, subprocess.SubprocessError) as e:
            logger.warning(f"Could not determine duration: {e}")
        return None


class AudioSpikeDetector:
    """Lightweight audio analysis to detect crowd noise spikes."""
    
    def __init__(self, threshold: float = 0.7):
        """
        Args:
            threshold: Audio spike detection threshold (0-1)
        """
        self.threshold = threshold
    
    def detect_audio_spikes(self, video_path: str, start_time: float, end_time: float) -> List[float]:
        """
        Detect audio spikes (crowd noise) in video segment.
        
        Args:
            video_path: Path to video file
            start_time: Segment start time
            end_time: Segment end time
            
        Returns:
            List of timestamps with detected audio spikes
        """
        logger.debug(f"Analyzing audio: {start_time:.1f}s - {end_time:.1f}s")
        
        # Extract audio using FFmpeg and analyze volume
        cmd = [
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-ss', str(start_time),
            '-t', str(end_time - start_time),
            '-i', video_path,
            '-af', 'volumedetect',
            '-f', 'null', '-'
        ]
        
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            
            # This is a simplified version - could be enhanced with librosa
            spikes = []
            
            # In production, use proper audio analysis library (librosa, scipy)
            # This is a placeholder that returns potential event times
            duration = end_time - start_time
            sample_interval = 10  # Check every 10 seconds
            
            for offset in range(0, int(duration), sample_interval):
                timestamp = start_time + offset
                spikes.append(timestamp)
            
            return spikes
            
        except subprocess.TimeoutExpired:
            logger.warning(f"Audio analysis timeout: {start_time:.1f}s - {end_time:.1f}s")
            return []


class MotionDetector:
    """Simple motion detection in scoreboard region."""
    
    def __init__(self, threshold: int = 25):
        """
        Args:
            threshold: Motion detection sensitivity (lower = more sensitive)
        """
        self.threshold = threshold
        self.prev_frame = None
    
    def detect_motion(self, frame: np.ndarray, roi_coords: Tuple[int, int, int, int]) -> bool:
        """
        Detect motion in ROI using frame differencing.
        
        Args:
            frame: Current video frame
            roi_coords: (x, y, width, height) of ROI
            
        Returns:
            True if significant motion detected
        """
        x, y, w, h = roi_coords
        roi = frame[y:y+h, x:x+w]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        
        if self.prev_frame is None:
            self.prev_frame = gray
            return True  # First frame always has "motion"
        
        # Calculate frame difference
        diff = cv2.absdiff(self.prev_frame, gray)
        _, thresh = cv2.threshold(diff, self.threshold, 255, cv2.THRESH_BINARY)
        motion_pixels = np.sum(thresh) / 255
        motion_percentage = motion_pixels / (w * h)
        
        self.prev_frame = gray
        
        # Detect if more than 5% of pixels changed
        return motion_percentage > 0.05
    
    def reset(self):
        """Reset detector state (call between chunks)."""
        self.prev_frame = None


class FrameChangeDetector:
    """Detect when scoreboard ROI has changed to skip redundant OCR."""
    
    def __init__(self, similarity_threshold: float = 0.95, spatial_diff_threshold: float = 0.018):
        """
        Args:
            similarity_threshold: Histogram correlation threshold (0-1)
            spatial_diff_threshold: Minimum fraction of downsampled ROI cells that shifted intensity
        """
        self.threshold = similarity_threshold
        self.spatial_diff_threshold = spatial_diff_threshold
        self.last_roi_hist = None
        self.last_roi_small = None
        self.frames_since_change = 0
        self.force_ocr_interval = 10  
    
    def has_changed(self, roi: np.ndarray) -> bool:
        """
        Check if ROI changed via histogram or localized spatial diff so single-digit
        flips (e.g. 6->7 or 8->9 with identical pixel counts) trigger OCR immediately.
        """
        self.frames_since_change += 1
        
        gray = roi if roi.ndim == 2 or roi.shape[2] == 1 else cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (48, 20), interpolation=cv2.INTER_AREA)
        hist = cv2.calcHist([gray], [0], None, [256], [0, 256])
        cv2.normalize(hist, hist)

        if self.frames_since_change >= self.force_ocr_interval or self.last_roi_hist is None or self.last_roi_small is None:
            self.frames_since_change = 0
            self.last_roi_hist = hist
            self.last_roi_small = small
            return True

        similarity = cv2.compareHist(self.last_roi_hist, hist, cv2.HISTCMP_CORREL)
        diff = np.abs(small.astype(np.int16) - self.last_roi_small.astype(np.int16))
        changed_ratio = float(np.mean(diff > 60))

        if similarity < self.threshold or changed_ratio > self.spatial_diff_threshold:
            self.last_roi_hist = hist
            self.last_roi_small = small
            self.frames_since_change = 0
            return True
        
        return False
    
    def reset(self):
        """Reset detector state (call between chunks)."""
        self.last_roi_hist = None
        self.last_roi_small = None
        self.frames_since_change = 0


class PerformanceLogger:
    """Track and log performance metrics."""
    
    def __init__(self):
        self.chunk_times = []
        self.total_frames = 0
        self.ocr_calls = 0
        self.skipped_frames = 0
        self.start_time = None
    
    def start_pipeline(self):
        """Mark pipeline start."""
        self.start_time = time.time()
        logger.info("=" * 60)
        logger.info("OPTIMIZED PIPELINE STARTING")
        logger.info("=" * 60)
    
    def log_chunk_start(self, chunk_id: int, start_time: float, end_time: float):
        """Log chunk processing start."""
        logger.info(f"Chunk {chunk_id}: {start_time:.1f}s - {end_time:.1f}s ({end_time - start_time:.1f}s duration)")
    
    def log_chunk_complete(self, chunk_id: int, elapsed: float, frames: int, ocr_calls: int, events: int):
        """Log chunk completion with metrics."""
        self.chunk_times.append(elapsed)
        self.total_frames += frames
        self.ocr_calls += ocr_calls
        
        throughput = frames / elapsed if elapsed > 0 else 0
        ocr_rate = (ocr_calls / frames * 100) if frames > 0 else 0
        
        logger.info(f"Chunk {chunk_id} complete: {elapsed:.1f}s | "
                   f"{frames} frames | {ocr_calls} OCR calls ({ocr_rate:.1f}%) | "
                   f"{events} events | {throughput:.1f} fps")
    
    def log_pipeline_complete(self, total_events: int):
        """Log final pipeline metrics."""
        if self.start_time is None:
            return
        
        total_time = time.time() - self.start_time
        avg_chunk_time = np.mean(self.chunk_times) if self.chunk_times else 0
        skip_rate = (self.skipped_frames / max(self.total_frames, 1)) * 100
        
        logger.info("=" * 60)
        logger.info("PIPELINE COMPLETE")
        logger.info(f"Total Time: {total_time:.1f}s ({total_time/60:.1f} min)")
        logger.info(f"Total Frames: {self.total_frames}")
        logger.info(f"OCR Calls: {self.ocr_calls}")
        logger.info(f"Skipped Frames: {self.skipped_frames} ({skip_rate:.1f}%)")
        logger.info(f"Total Events: {total_events}")
        logger.info(f"Chunks Processed: {len(self.chunk_times)}")
        logger.info(f"Avg Chunk Time: {avg_chunk_time:.1f}s")
        logger.info(f"Overall Throughput: {self.total_frames / total_time:.1f} fps")
        logger.info("=" * 60)

# CONFIGURATION
class ScoreboardConfig:
    """ROI configuration for scoreboard regions (calibrated for 1080p broadcasts)."""

    DEFAULTS = {
        'score': {'x': 140, 'y': 620, 'width': 100, 'height': 50},
        'overs': {'x': 140, 'y': 670, 'width': 60, 'height': 30},
        'batsman_name': {'x': 274, 'y': 620, 'width': 535, 'height': 40},  # Calibrated: HD overlay
        'bowler_name': {'x': 500, 'y': 670, 'width': 300, 'height': 30},  # Bowler name strip (below batsman row)
    }

    def __init__(self, config_file: Optional[str] = None):
        self.custom_roi_provided: bool = bool(config_file and Path(config_file).exists())
        self._load_config(config_file)
        self.use_gpu = False
        # start_time can be set from config or CLI
        # end_time caps how far into the video scanning goes (None = scan to the end)
        self.end_time: Optional[float] = None

    def _load_config(self, config_file: Optional[str]):
        """Load from file or use calibrated defaults."""
        self.suggested_start_time = None  # Default
        if config_file and Path(config_file).exists():
            with open(config_file, 'r') as f:
                cfg = json.load(f)
            self.roi_x = cfg.get('roi_x', self.DEFAULTS['score']['x'])
            self.roi_y = cfg.get('roi_y', self.DEFAULTS['score']['y'])
            self.roi_width = cfg.get('roi_width', self.DEFAULTS['score']['width'])
            self.roi_height = cfg.get('roi_height', self.DEFAULTS['score']['height'])
            self.overs_roi_x = cfg.get('overs_roi_x', self.DEFAULTS['overs']['x'])
            self.overs_roi_y = cfg.get('overs_roi_y', self.DEFAULTS['overs']['y'])
            self.overs_roi_width = cfg.get('overs_roi_width', self.DEFAULTS['overs']['width'])
            self.overs_roi_height = cfg.get('overs_roi_height', self.DEFAULTS['overs']['height'])
            # Batsman name ROI
            self.batsman_roi_x = cfg.get('batsman_roi_x', self.DEFAULTS['batsman_name']['x'])
            self.batsman_roi_y = cfg.get('batsman_roi_y', self.DEFAULTS['batsman_name']['y'])
            self.batsman_roi_width = cfg.get('batsman_roi_width', self.DEFAULTS['batsman_name']['width'])
            self.batsman_roi_height = cfg.get('batsman_roi_height', self.DEFAULTS['batsman_name']['height'])
            # Bowler name ROI
            self.bowler_roi_x = cfg.get('bowler_roi_x', self.DEFAULTS['bowler_name']['x'])
            self.bowler_roi_y = cfg.get('bowler_roi_y', self.DEFAULTS['bowler_name']['y'])
            self.bowler_roi_width = cfg.get('bowler_roi_width', self.DEFAULTS['bowler_name']['width'])
            self.bowler_roi_height = cfg.get('bowler_roi_height', self.DEFAULTS['bowler_name']['height'])
            # Suggested start time from auto-calibration
            self.suggested_start_time = cfg.get('suggested_start_time', None)
            self.start_time = float(self.suggested_start_time) if self.suggested_start_time else 0.0
        else:
            self.roi_x = self.DEFAULTS['score']['x']
            self.roi_y = self.DEFAULTS['score']['y']
            self.roi_width = self.DEFAULTS['score']['width']
            self.roi_height = self.DEFAULTS['score']['height']
            self.overs_roi_x = self.DEFAULTS['overs']['x']
            self.overs_roi_y = self.DEFAULTS['overs']['y']
            self.overs_roi_width = self.DEFAULTS['overs']['width']
            self.overs_roi_height = self.DEFAULTS['overs']['height']
            # Batsman name ROI
            self.batsman_roi_x = self.DEFAULTS['batsman_name']['x']
            self.batsman_roi_y = self.DEFAULTS['batsman_name']['y']
            self.batsman_roi_width = self.DEFAULTS['batsman_name']['width']
            self.batsman_roi_height = self.DEFAULTS['batsman_name']['height']
            # Bowler name ROI
            self.bowler_roi_x = self.DEFAULTS['bowler_name']['x']
            self.bowler_roi_y = self.DEFAULTS['bowler_name']['y']
            self.bowler_roi_width = self.DEFAULTS['bowler_name']['width']
            self.bowler_roi_height = self.DEFAULTS['bowler_name']['height']
            self.start_time = 0.0

        logger.info(f"Score ROI: ({self.roi_x}, {self.roi_y}) {self.roi_width}x{self.roi_height}")
        logger.info(f"Overs ROI: ({self.overs_roi_x}, {self.overs_roi_y}) {self.overs_roi_width}x{self.overs_roi_height}")
        logger.info(f"Batsman ROI: ({self.batsman_roi_x}, {self.batsman_roi_y}) {self.batsman_roi_width}x{self.batsman_roi_height}")
        logger.info(f"Bowler ROI: ({self.bowler_roi_x}, {self.bowler_roi_y}) {self.bowler_roi_width}x{self.bowler_roi_height}")

    def save(self, config_file: str, suggested_start_time: int = None):
        """Persist configuration to JSON file."""
        config = {
            'roi_x': self.roi_x, 'roi_y': self.roi_y,
            'roi_width': self.roi_width, 'roi_height': self.roi_height,
            'overs_roi_x': self.overs_roi_x, 'overs_roi_y': self.overs_roi_y,
            'overs_roi_width': self.overs_roi_width, 'overs_roi_height': self.overs_roi_height,
            'batsman_roi_x': self.batsman_roi_x, 'batsman_roi_y': self.batsman_roi_y,
            'batsman_roi_width': self.batsman_roi_width, 'batsman_roi_height': self.batsman_roi_height,
            'bowler_roi_x': self.bowler_roi_x, 'bowler_roi_y': self.bowler_roi_y,
            'bowler_roi_width': self.bowler_roi_width, 'bowler_roi_height': self.bowler_roi_height,
        }
        if suggested_start_time is not None:
            config['suggested_start_time'] = suggested_start_time
        with open(config_file, 'w') as f:
            json.dump(config, f, indent=2)
        logger.info(f"Config saved to {config_file}")


# DATA MODELS
class ScoreState:
    """Immutable cricket score representation."""

    def __init__(self, runs: int = 0, wickets: int = 0):
        self.runs = runs
        self.wickets = wickets  # -1 = runs-only mode

    def __repr__(self) -> str:
        return f"{self.runs}/{self.wickets}" if self.wickets >= 0 else str(self.runs)

    def __eq__(self, other) -> bool:
        if other is None:
            return False
        return self.runs == other.runs and self.wickets == other.wickets


class BatsmanState:
    """Tracks individual batsman state (name, runs, balls)."""
    
    def __init__(self, name: str, runs: int, balls: int):
        self.name = name
        self.runs = runs
        self.balls = balls
    
    def __repr__(self) -> str:
        return f"{self.name}: {self.runs}({self.balls})"
    
    def __eq__(self, other) -> bool:
        if other is None or not isinstance(other, BatsmanState):
            return False
        return self.name == other.name and self.runs == other.runs and self.balls == other.balls

    def __hash__(self) -> int:
        return hash((self.runs, self.wickets))


# TEXT PARSING (Separator-Agnostic, Wicket-Prioritized)
# OCR corrections: common misreadings 
OCR_CORRECTIONS = {
    'O': '0', 'o': '0',
    'S': '5', 's': '5',
    'I': '1', 'l': '1', '|': '1',
    'B': '8',
    'b': '6',  
    'G': '6', 'g': '6',  
}


def clean_ocr_text(text: str) -> str:
    """Fix common OCR misreadings typos."""
    for old, new in OCR_CORRECTIONS.items():
        text = text.replace(old, new)
    return text


def parse_batsmen_details(text: str) -> Tuple[Optional[BatsmanState], Optional[BatsmanState]]:
    """
    Parse the two-batsman strip from OCR text.
    
    Format: "TARLING 3 10 HAMD WAHEED 10 19"
    - TARLING: 3 runs, 10 balls
    - HAMD WAHEED: 10 runs, 19 balls
    
    Also handles variations with triangle markers or spacing issues.
    
    Args:
        text: Raw OCR text from batsman ROI
    
    Returns:
        Tuple of (Batsman1, Batsman2) or (None, None) if parsing fails
    """
    if not text:
        return None, None
    
    # Clean OCR errors
    text = clean_ocr_text(text.upper())
    
    # Remove leading triangle/digit markers (6, 9, ▶, etc.)
    text = re.sub(r'^[▶►▷▸>•·●649]\s+', '', text)
    
    # Pattern: [NAME] [RUNS] [BALLS] [NAME] [RUNS] [BALLS]
    # Allows multi-word names (e.g., "HAMD WAHEED")
    # Pattern matches: 2+ uppercase letters, followed by 1-3 digit numbers
    pattern = re.compile(
        r'([A-Z][A-Z\s]{2,?}?)\s+(\d{1,3})\s+(\d{1,3})\s+'  # Batsman 1
        r'([A-Z][A-Z\s]{2,?}?)\s+(\d{1,3})\s+(\d{1,3})'     # Batsman 2
    )
    
    match = pattern.search(text)
    if match:
        # Extract and clean names (remove extra whitespace)
        name1 = ' '.join(match.group(1).strip().split())
        runs1 = int(match.group(2))
        balls1 = int(match.group(3))
        
        name2 = ' '.join(match.group(4).strip().split())
        runs2 = int(match.group(5))
        balls2 = int(match.group(6))
        
        # Sanity check: runs and balls should be reasonable
        if runs1 <= 300 and balls1 <= 200 and runs2 <= 300 and balls2 <= 200:
            b1 = BatsmanState(name1, runs1, balls1)
            b2 = BatsmanState(name2, runs2, balls2)
            logger.debug(f"   Parsed batsmen: {b1} | {b2}")
            return b1, b2
    
    logger.debug(f"   Could not parse batsmen from: '{text}'")
    return None, None



# Common player name OCR corrections
PLAYER_NAME_CORRECTIONS = {
    '0': 'O', 'o': 'O',  # Reverse of score corrections
    '1': 'I', 'l': 'I', '|': 'I',
    '5': 'S',
    '6': 'G',
    '8': 'B',
}

# Regex patterns for striker extraction
# Triangle markers: ▶, ►, ▷, >, or OCR misreads (6, 9, 4)
TRIANGLE_PATTERN = re.compile(
    r'(?:[▶►▷▸>]|^[649]\s)'  # Triangle or leading digit (OCR misread)
    r'\s*'                    # Optional whitespace
    r'([A-Z][A-Z]+)'          # Capture: Name (2+ uppercase letters)
    r'(?:\s+\d+)?'            # Optional: runs
    r'(?:\s*\(\d+\)|\s+\d+)?', # Optional: (balls) or balls
    re.IGNORECASE
)

# Alternative pattern: "NAME runs(balls)" or "NAME runs balls"
NAME_STATS_PATTERN = re.compile(
    r'\b([A-Z][A-Z]{2,})\s+'   # Name: 3+ letters
    r'\d+\s*'                  # Runs
    r'(?:\(\d+\)|\d+)',        # (balls) or balls
    re.IGNORECASE
)


def clean_player_name(text: str) -> str:
    """
    Extract striker name from OCR text using regex anchoring on triangle marker.
    
    Handles multiple formats:
    - "▶ KOHLI 12(8) | ROHIT 5(2)" → "KOHLI"
    - "6 THURSTANCE 11 13 IBRAHIM 14 22" → "THURSTANCE" 
    - "Total 45/2 | ▶ KOHLI 12(8) | ROHIT 5(2)" → "KOHLI"
    
    Strategy:
    1. Regex search for triangle marker (▶, >, or misread 6/9) + NAME
    2. Fallback: First NAME followed by numbers (runs/balls pattern)
    3. Last resort: First alphabetic word with 3+ characters
    
    Args:
        text: Raw OCR text from batsman name region
    
    Returns:
        Cleaned player name (e.g., 'KOHLI', 'THURSTANCE')
    """
    if not text:
        logger.debug(f"Raw Name OCR: '' -> Parsed: 'Unknown'")
        return 'Unknown'
    
    original_text = text
    text_upper = text.upper()
    
    # === Strategy 1: Triangle Anchor Pattern ===
    # Look for triangle (▶, >, ►) or OCR misread (6, 9, 4) followed by name
    triangle_match = TRIANGLE_PATTERN.search(text_upper)
    if triangle_match:
        name = triangle_match.group(1)
        # Apply letter corrections
        for old, new in PLAYER_NAME_CORRECTIONS.items():
            name = name.replace(old, new)
        if len(name) >= 3:
            logger.debug(f"Raw Name OCR: '{original_text}' -> Parsed: '{name}' (triangle anchor)")
            return name
    
    # === Strategy 2: Leading digit + First Name ===
    # Format: "6 THURSTANCE 11 13 IBRAHIM 14 22"
    tokens = text_upper.split()
    if len(tokens) >= 2:
        start_idx = 0
        # Skip leading single digit (triangle misread)
        if tokens[0].isdigit() and len(tokens[0]) == 1:
            start_idx = 1
        
        # First valid name token after potential triangle
        for token in tokens[start_idx:]:
            cleaned = re.sub(r'[^A-Z]', '', token)
            if len(cleaned) >= 3 and cleaned.isalpha():
                for old, new in PLAYER_NAME_CORRECTIONS.items():
                    cleaned = cleaned.replace(old, new)
                logger.debug(f"Raw Name OCR: '{original_text}' -> Parsed: '{cleaned}' (first-name)")
                return cleaned
    
    # === Strategy 3: Name + Stats Pattern ===
    # Look for "NAME runs(balls)" or "NAME runs balls"
    stats_match = NAME_STATS_PATTERN.search(text_upper)
    if stats_match:
        name = stats_match.group(1)
        for old, new in PLAYER_NAME_CORRECTIONS.items():
            name = name.replace(old, new)
        if len(name) >= 3:
            logger.debug(f"Raw Name OCR: '{original_text}' -> Parsed: '{name}' (stats pattern)")
            return name
    
    # === Strategy 4: Fallback - longest alphabetic word ===
    words = re.findall(r'[A-Z]{3,}', text_upper)
    if words:
        name = max(words, key=len)
        for old, new in PLAYER_NAME_CORRECTIONS.items():
            name = name.replace(old, new)
        logger.debug(f"Raw Name OCR: '{original_text}' -> Parsed: '{name}' (fallback)")
        return name
    
    logger.debug(f"Raw Name OCR: '{original_text}' -> Parsed: 'Unknown' (no match)")
    return 'Unknown'


# Regex patterns for stripping bowling figures from OCR text
# Matches: "2-14", "3-0-14-1", "2/45", "3.2", "0-14", "1/0", "(2-14)", etc.
BOWLING_FIGURES_PATTERN = re.compile(
    r'\s*'
    r'(?:'
    r'\(?\d{1,2}(?:\.\d)?[\-/]\d{1,2}(?:[\-/]\d{1,3}){0,2}\)?'  # 2-14, 3-0-14-1, 2/45, (2-14)
    r'|\d{1,2}\.\d'                                                # 3.2 (overs bowled)
    r')'
    r'\s*'
)


def clean_bowler_name(text: str) -> str:
    """
    Extract bowler name from OCR text, stripping bowling figures.
    
    Handles multiple broadcast formats:
    - "BOULT 2-14"          → "BOULT"
    - "BUMRAH 3.2-0-19-2"  → "BUMRAH"
    - "STARC 1/45"          → "STARC"
    - "CUMMINS (2-14)"      → "CUMMINS"
    - "DE VILLIERS 0-12"    → "DE VILLIERS"  (multi-word names)
    - "4 BOULT 2-14"        → "BOULT"  (leading misread digit)
    
    Strategy:
    1. Strip all bowling figure patterns (overs-maidens-runs-wickets)
    2. Strip leading misread digits (triangle/marker OCR errors)
    3. Apply PLAYER_NAME_CORRECTIONS for OCR digit→letter fixes
    4. Return longest valid alphabetic name token(s)
    
    Args:
        text: Raw OCR text from bowler name region
    
    Returns:
        Cleaned bowler name (e.g., 'BOULT', 'BUMRAH') or 'Unknown'
    """
    if not text:
        logger.debug(f"Raw Bowler OCR: '' -> Parsed: 'Unknown'")
        return 'Unknown'
    
    original_text = text
    text_upper = text.upper().strip()
    
    # Step 1: Strip bowling figures patterns
    cleaned = BOWLING_FIGURES_PATTERN.sub(' ', text_upper).strip()
    
    # Step 2: Remove leading single digit (triangle/marker misread)
    cleaned = re.sub(r'^[▶►▷▸>649]\s+', '', cleaned)
    
    # Step 3: Remove any remaining isolated numbers
    cleaned = re.sub(r'\b\d+\b', '', cleaned).strip()
    
    # Step 4: Collapse whitespace
    cleaned = ' '.join(cleaned.split())
    
    # Step 5: Apply letter corrections and extract valid name tokens
    if cleaned:
        # Apply corrections
        for old, new in PLAYER_NAME_CORRECTIONS.items():
            cleaned = cleaned.replace(old, new)
        
        # Extract alphabetic words (3+ chars)
        name_tokens = re.findall(r'[A-Z]{2,}', cleaned)
        if name_tokens:
            # Reconstruct name (handles multi-word names like "DE VILLIERS")
            name = ' '.join(name_tokens)
            if len(name) >= 2:
                logger.debug(f"Raw Bowler OCR: '{original_text}' -> Parsed: '{name}'")
                return name
    
    # Fallback: try finding any 3+ letter alphabetic words in original text
    words = re.findall(r'[A-Z]{3,}', text_upper)
    if words:
        name = max(words, key=len)
        for old, new in PLAYER_NAME_CORRECTIONS.items():
            name = name.replace(old, new)
        logger.debug(f"Raw Bowler OCR: '{original_text}' -> Parsed: '{name}' (fallback)")
        return name
    
    logger.debug(f"Raw Bowler OCR: '{original_text}' -> Parsed: 'Unknown'")
    return 'Unknown'


def parse_overs(text: str) -> Optional[Tuple[int, int]]:
    """Parse overs string '14.2' -> (14, 2)."""
    cleaned = re.sub(r'[^0-9.]', '', clean_ocr_text(text))
    match = re.search(r'(\d{1,2})\.(\d)', cleaned)
    if match:
        overs, balls = int(match.group(1)), int(match.group(2))
        if overs <= 50 and balls <= 5:
            return (overs, balls)
    return None


def parse_score(text: str, prev_wickets: Optional[int] = None) -> Optional[ScoreState]:
    """
    Parse score text across broadcast scoreboard formats.

    Supports:
    - Standard slash/dash/pipe separators: "145/3", "145-3", "145 - 3", "145|3"
    - Embedded labels/overs: "IND 145/3 (18.2)", "SCORE 145-3*", "145/3 T:180"
    - Broken OCR splits across boxes: "94/ /7" -> 94/7, "/7 92/" -> 92/7, "2/7 92/" -> 92/7
    - Ignores hanging dash noise before a clean score: "2- 91/7" -> 91/7, ".1- 128/9" -> 128/9
    - Australian wickets-first format when unambiguous: "3/145", "3-145"
    - Space-separated: "145 3"
    - Last-digit heuristic: "1453" -> 145/3 (when prev_wickets context is available)
    - Runs-only fallback: "145"
    """
    if not text or not text.strip():
        return None

    # Step 1: Try clean explicit '/' tokens before converting dashes/pipes (prevents "2- 91/7" -> "91/2")
    raw_clean = clean_ocr_text(text)
    slash_collapsed = re.sub(r'/\s*/+', '/', raw_clean)
    slash_matches = list(re.finditer(r'(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)', slash_collapsed))

    # Step 2: Normalize dashes/pipes/backslash separators only when digits surround them
    pre_normalized = re.sub(r'(?<=\d)\s*[f|\\–—-]\s*(?=\d)', '/', text)
    text = clean_ocr_text(pre_normalized)
    original = text

    # Collapse duplicated/spaced slashes like "94/ /7" -> "94/7"
    normalized = re.sub(r'/\s*/+', '/', text)

    # Reconstruct transposed/duplicated box splits seen on broadcast overlays (e.g. "/7 92/", "2/7 92/", "108/ 3/8")
    fwd_split = re.search(r'(?<!\d)(\d{1,3})/\s+\d{1,2}/(\d{1,2})(?!\d)', slash_collapsed)
    if fwd_split:
        runs_s, wkt_s = int(fwd_split.group(1)), int(fwd_split.group(2))
        if runs_s <= 999 and 0 <= wkt_s <= 10:
            return ScoreState(runs_s, wkt_s)

    dup_split = re.search(r'(?<!\d)(\d{1,3})/(\d{1,2})\s+(\d{2,3})/(?!\d)', slash_collapsed)
    if dup_split and dup_split.group(3).endswith(dup_split.group(1)):
        runs_s, wkt_s = int(dup_split.group(3)), int(dup_split.group(2))
        if runs_s <= 999 and 0 <= wkt_s <= 10:
            return ScoreState(runs_s, wkt_s)

    rev_split = re.search(r'(?<!\d)/(\d{1,2})\s+(\d{1,3})/(?!\d)', slash_collapsed)
    if rev_split:
        wkt_s, runs_s = int(rev_split.group(1)), int(rev_split.group(2))
        if runs_s <= 999 and 0 <= wkt_s <= 10:
            return ScoreState(runs_s, wkt_s)

    # === STRATEGY 1: Explicit separator token ("145/3", "IND 145-3 (18.2)", "3/145") ===
    candidate_iter = slash_matches or list(re.finditer(r'(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)', normalized))
    standard_candidates: List[ScoreState] = []
    aus_candidates: List[ScoreState] = []
    for m in candidate_iter:
        first, second = int(m.group(1)), int(m.group(2))
        if first <= 999 and 0 <= second <= 10:
            standard_candidates.append(ScoreState(first, second))
        elif 0 <= first <= 10 and 10 < second <= 999:
            aus_candidates.append(ScoreState(second, first))

    if standard_candidates:
        if prev_wickets is not None and len(standard_candidates) > 1:
            matching = [c for c in standard_candidates if c.wickets in (prev_wickets, prev_wickets + 1)]
            if matching:
                return max(matching, key=lambda c: c.runs)
        return standard_candidates[0] if len(standard_candidates) == 1 else max(standard_candidates, key=lambda c: c.runs)

    if aus_candidates:
        return aus_candidates[0]

    # === STRATEGY 2: Space-separated "145 3" ===
    space_match = re.match(r'^(\d{1,3})\s+(\d{1,2})$', original.strip())
    if space_match:
        runs, wickets = int(space_match.group(1)), int(space_match.group(2))
        if runs <= 999 and 0 <= wickets <= 10:
            logger.debug(f"Parsed space-separated: '{original}' -> {runs}/{wickets}")
            return ScoreState(runs, wickets)

    # === STRATEGY 3: Last-digit heuristic for concatenated strings ===
    # If OCR reads "1352" and prev_wickets was 1, assume last digit is wickets
    digits_only = re.sub(r'[^0-9]', '', normalized)
    if len(digits_only) >= 2 and prev_wickets is not None:
        last_digit = int(digits_only[-1])
        # Wicket must be plausible: same or +1 from previous
        if 0 <= last_digit <= 10 and last_digit in (prev_wickets, prev_wickets + 1):
            runs_str = digits_only[:-1]
            if runs_str and len(runs_str) <= 3:
                runs = int(runs_str)
                if runs <= 999:
                    logger.debug(f"Parsed last-digit heuristic: '{original}' -> {runs}/{last_digit}")
                    return ScoreState(runs, last_digit)

    # === STRATEGY 4: Runs-only fallback ===
    if re.match(r'^\d{1,3}$', digits_only) and len(digits_only) <= 3:
        runs = int(digits_only)
        if runs <= 999:
            return ScoreState(runs, -1)  # -1 = runs-only mode

    return None


# OCR ENGINE
class OCRScoreReader:
    """Reads cricket scores from video frames using EasyOCR."""

    UPSCALE = 3
    OCR_ALLOWLIST = '0123456789/.-'
    
    def __init__(self, config: ScoreboardConfig, use_gpu: bool = False):
        self.config = config
        self.reader = _build_ocr_reader()
        self._preferred_preprocess = "binary"
        self._light_wins = 0

    def _preprocess(self, roi) -> any:
        """Preprocessing pipeline: grayscale -> upscale -> blur -> CLAHE -> OTSU -> invert -> morph."""
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, None, fx=self.UPSCALE, fy=self.UPSCALE, interpolation=cv2.INTER_CUBIC)
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        gray = clahe.apply(gray)
        _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        binary = cv2.bitwise_not(binary)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2))
        return cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)

    def _preprocess_light(self, roi) -> any:
        """Fallback upscaled grayscale crop (handles dark-on-light or colored broadcast overlays)."""
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, None, fx=self.UPSCALE, fy=self.UPSCALE, interpolation=cv2.INTER_CUBIC)

    def _extract_raw_region(self, frame, x: int, y: int, w: int, h: int) -> Optional[any]:
        """Extract raw BGR crop clamped to frame bounds."""
        try:
            height, width = frame.shape[:2]
            x = max(0, min(x, max(0, width - w)))
            y = max(0, min(y, max(0, height - h)))
            roi = frame[y:y+h, x:x+w]
            return roi if roi.size > 0 else None
        except Exception:
            return None

    def _extract_region(self, frame, x: int, y: int, w: int, h: int, debug_path: Optional[str] = None) -> Optional[any]:
        """Extract and preprocess a region from frame."""
        try:
            height, width = frame.shape[:2]
            x, y = min(x, width - w), min(y, height - h)
            roi = frame[y:y+h, x:x+w]

            if debug_path:
                cv2.imwrite(f"{debug_path}_raw.jpg", roi)

            processed = self._preprocess(roi)

            if debug_path:
                cv2.imwrite(f"{debug_path}_processed.jpg", processed)

            return processed
        except Exception as e:
            logger.debug(f"ROI extraction error: {e}")
            return None

    def extract_score_roi(self, frame, debug_path: Optional[str] = None) -> Optional[any]:
        """Extract and preprocess score region."""
        path = f"{debug_path}_score" if debug_path else None
        return self._extract_region(
            frame,
            self.config.roi_x, self.config.roi_y,
            self.config.roi_width, self.config.roi_height,
            path
        )

    def extract_raw_score_roi(self, frame) -> Optional[any]:
        """Extract raw BGR score region for fallback OCR on light/colored scoreboards."""
        return self._extract_raw_region(
            frame,
            self.config.roi_x, self.config.roi_y,
            self.config.roi_width, self.config.roi_height,
        )

    def extract_overs_roi(self, frame, debug_path: Optional[str] = None) -> Optional[any]:
        """Extract overs region."""
        path = f"{debug_path}_overs" if debug_path else None
        return self._extract_region(
            frame,
            self.config.overs_roi_x, self.config.overs_roi_y,
            self.config.overs_roi_width, self.config.overs_roi_height,
            path
        )

    def extract_batsman_name_roi(self, frame, debug_path: Optional[str] = None) -> Optional[any]:
        """
        Extract batsman name region WITHOUT heavy preprocessing.
        
        Unlike score ROI, we don't apply binary thresholding because
        player names need to preserve letter shapes (especially for
        distinguishing O from 0, I from 1, etc.)
        """
        # Skip if ROI not configured (x=0, y=0 means unconfigured)
        if self.config.batsman_roi_x == 0 and self.config.batsman_roi_y == 0:
            return None
        
        try:
            height, width = frame.shape[:2]
            
            x = self.config.batsman_roi_x
            y = self.config.batsman_roi_y
            w = self.config.batsman_roi_width
            h = self.config.batsman_roi_height
            
            # Clamp to frame bounds
            x = max(0, min(x, width - w))
            y = max(0, min(y, height - h))
            
            # Extract raw ROI - keep original colors for best OCR on broadcast text
            roi = frame[y:y+h, x:x+w].copy()
            
            # Upscale for better OCR accuracy
            roi = cv2.resize(roi, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            
            if debug_path:
                cv2.imwrite(f"{debug_path}_batsman.jpg", roi)
            
            return roi
            
        except Exception as e:
            logger.debug(f"Batsman ROI extraction error: {e}")
            return None

    def read_batsman_name(self, frame, timestamp: float = 0.0, debug_dir: str = None) -> str:
        """
        Read batsman name from frame using the configured ROI.
        
        Args:
            frame: Video frame (BGR numpy array)
            timestamp: Frame timestamp for debug logging
            debug_dir: Optional directory to save failed ROI images for inspection
        
        Returns:
            Cleaned player name or 'Unknown' if extraction fails
        """
        roi = self.extract_batsman_name_roi(frame)
        if roi is None:
            return 'Unknown'
        
        try:
            # Try multiple OCR strategies for better accuracy
            
            # Strategy 1: Paragraph mode (default, best for multi-word names)
            results = self.reader.readtext(roi, detail=1, paragraph=True)
            if results and len(results) > 0:
                raw_text = ' '.join([r[1] for r in results if len(r) > 1])
                if raw_text.strip():
                    confidence = max([r[2] for r in results if len(r) > 2], default=0.0)
                    cleaned_name = clean_player_name(raw_text)
                    
                    # Always log name OCR attempts (INFO level for visibility)
                    logger.info(f"   📝 Name OCR: '{raw_text}' (conf={confidence:.2f}) → '{cleaned_name}'")
                    
                    # If we got a valid name, return it
                    if cleaned_name != 'Unknown':
                        return cleaned_name
            
            # Strategy 2: Word-by-word mode (fallback for low confidence)
            results = self.reader.readtext(roi, detail=1, paragraph=False)
            if results and len(results) > 0:
                raw_text = ' '.join([r[1] for r in results if len(r) > 1])
                if raw_text.strip():
                    cleaned_name = clean_player_name(raw_text)
                    
                    logger.info(f"   📝 Name OCR (fallback): '{raw_text}' → '{cleaned_name}'")
                    
                    if cleaned_name != 'Unknown':
                        return cleaned_name
            
            # OCR failed - save debug image if requested, but use DEBUG level to avoid spam
            # (Scoreboard State Manager in IntegratedDetector handles warning-level logging)
            if debug_dir:
                from pathlib import Path
                debug_path = Path(debug_dir) / f"ocr_failed_{timestamp:.1f}s.jpg"
                Path(debug_dir).mkdir(parents=True, exist_ok=True)
                cv2.imwrite(str(debug_path), roi)
                logger.debug(f"⚠️  Could not extract player name at {timestamp:.1f}s (no text detected)")
                logger.debug(f"   💾 Saved ROI for inspection: {debug_path}")
            else:
                logger.debug(f"⚠️  Could not extract player name at {timestamp:.1f}s (no text detected)")
            
            return 'Unknown'
            
        except Exception as e:
            logger.warning(f"Batsman name OCR error at {timestamp:.1f}s: {e}")
            return 'Unknown'

    def extract_bowler_name_roi(self, frame, debug_path: Optional[str] = None) -> Optional[any]:
        """
        Extract bowler name region WITHOUT heavy preprocessing.
        
        Light preprocessing only (upscale + keep original colors) to preserve
        letter shapes for name OCR. Same approach as batsman name ROI.
        """
        # Skip if ROI not configured (x=0, y=0 means unconfigured)
        if self.config.bowler_roi_x == 0 and self.config.bowler_roi_y == 0:
            return None
        
        try:
            height, width = frame.shape[:2]
            
            x = self.config.bowler_roi_x
            y = self.config.bowler_roi_y
            w = self.config.bowler_roi_width
            h = self.config.bowler_roi_height
            
            # Clamp to frame bounds
            x = max(0, min(x, width - w))
            y = max(0, min(y, height - h))
            
            # Extract raw ROI - keep original colors for best OCR on broadcast text
            roi = frame[y:y+h, x:x+w].copy()
            
            # Upscale for better OCR accuracy
            roi = cv2.resize(roi, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            
            if debug_path:
                cv2.imwrite(f"{debug_path}_bowler.jpg", roi)
            
            return roi
            
        except Exception as e:
            logger.debug(f"Bowler ROI extraction error: {e}")
            return None

    def read_bowler_name(self, frame, timestamp: float = 0.0, debug_dir: str = None) -> str:
        """
        Read bowler name from frame using the configured bowler ROI.
        
        Applies `clean_bowler_name()` to strip bowling figures (e.g., "BOULT 2-14" → "BOULT").
        
        Args:
            frame: Video frame (BGR numpy array)
            timestamp: Frame timestamp for debug logging
            debug_dir: Optional directory to save failed ROI images for inspection
        
        Returns:
            Cleaned bowler name or 'Unknown' if extraction fails
        """
        roi = self.extract_bowler_name_roi(frame)
        if roi is None:
            return 'Unknown'
        
        try:
            # Strategy 1: Paragraph mode (best for "BOULT 2-0-14-1" style text)
            results = self.reader.readtext(roi, detail=1, paragraph=True)
            if results and len(results) > 0:
                raw_text = ' '.join([r[1] for r in results if len(r) > 1])
                if raw_text.strip():
                    confidence = max([r[2] for r in results if len(r) > 2], default=0.0)
                    cleaned_name = clean_bowler_name(raw_text)
                    
                    logger.info(f"   🎳 Bowler OCR: '{raw_text}' (conf={confidence:.2f}) → '{cleaned_name}'")
                    
                    if cleaned_name != 'Unknown':
                        return cleaned_name
            
            # Strategy 2: Word-by-word mode (fallback)
            results = self.reader.readtext(roi, detail=1, paragraph=False)
            if results and len(results) > 0:
                raw_text = ' '.join([r[1] for r in results if len(r) > 1])
                if raw_text.strip():
                    cleaned_name = clean_bowler_name(raw_text)
                    
                    logger.info(f"   🎳 Bowler OCR (fallback): '{raw_text}' → '{cleaned_name}'")
                    
                    if cleaned_name != 'Unknown':
                        return cleaned_name
            
            # OCR failed
            if debug_dir:
                from pathlib import Path
                debug_path = Path(debug_dir) / f"bowler_ocr_failed_{timestamp:.1f}s.jpg"
                Path(debug_dir).mkdir(parents=True, exist_ok=True)
                cv2.imwrite(str(debug_path), roi)
                logger.debug(f"⚠️  Could not extract bowler name at {timestamp:.1f}s")
            else:
                logger.debug(f"⚠️  Could not extract bowler name at {timestamp:.1f}s")
            
            return 'Unknown'
            
        except Exception as e:
            logger.warning(f"Bowler name OCR error at {timestamp:.1f}s: {e}")
            return 'Unknown'

    def read_score(
        self,
        roi_image,
        min_confidence: float = 0.4,
        prev_wickets: Optional[int] = None,
        raw_roi=None,
    ) -> Tuple[Optional[ScoreState], float, str]:
        """
        Read score from preprocessed ROI with confidence filtering.
        Falls back to lightly upscaled grayscale crop when binary thresholding
        fails (e.g. dark text on light/colored scoreboard backgrounds).
        """
        best_conf = 0.0
        best_text = "<empty>"
        candidates = [("binary", roi_image)]
        if raw_roi is not None:
            light_img = self._preprocess_light(raw_roi)
            if self._preferred_preprocess == "light":
                candidates = [("light", light_img), ("binary", roi_image)]
            else:
                candidates.append(("light", light_img))

        for mode_name, candidate_img in candidates:
            try:
                results = self.reader.readtext(candidate_img, detail=1, allowlist=self.OCR_ALLOWLIST, paragraph=False)
                if not results:
                    continue

                texts = [r[1] for r in results]
                confidences = [r[2] for r in results]
                raw_text = ' '.join(texts)
                avg_conf = sum(confidences) / len(confidences)

                if avg_conf > best_conf:
                    best_conf = avg_conf
                    best_text = raw_text

                if avg_conf < min_confidence:
                    logger.debug(f"Low confidence ({avg_conf:.2f}): '{raw_text}'")
                    continue

                parsed = parse_score(raw_text, prev_wickets)
                if parsed is not None:
                    if mode_name == "binary":
                        self._light_wins = 0
                        self._preferred_preprocess = "binary"
                    else:
                        self._light_wins += 1
                        if self._light_wins >= 3:
                            self._preferred_preprocess = "light"
                    return parsed, avg_conf, raw_text
            except Exception as e:
                logger.debug(f"OCR error: {e}")

        return None, best_conf, best_text

    def read_overs(self, roi_image) -> Optional[Tuple[int, int]]:
        """Read overs from preprocessed ROI."""
        try:
            results = self.reader.readtext(roi_image, detail=0, allowlist=self.OCR_ALLOWLIST, paragraph=False)
            text = ' '.join(results) if results else ""
            return parse_overs(text) if text.strip() else None
        except Exception as e:
            logger.debug(f"Overs OCR error: {e}")
            return None


# EVENT DETECTION
class EventDetector:
    """
    Detects cricket events (FOUR, SIX) from score changes.
    Uses median smoothing, new-ball logic, and sanity bounds.
    """

    MAX_RUNS_PER_BALL = 8
    MAX_WICKET_GAP_RUNS = 15
    CORRECTION_PERSISTENCE_SECONDS = 3.0
    RESET_PERSISTENCE_SECONDS = 60.0

    def __init__(self, cooldown_seconds: float = 10.0, history_size: int = 3):
        self.cooldown = cooldown_seconds
        self.history_size = history_size
        self.reset()

    def reset(self):
        """Reset all state."""
        self.last_event_time = -999.0
        self.last_stable_score: Optional[ScoreState] = None
        self.first_stable_score: Optional[ScoreState] = None
        self.first_stable_time: Optional[float] = None
        self.last_stable_time: Optional[float] = None
        self.max_wickets_seen: int = -1
        self.last_over: Optional[Tuple[int, int]] = None
        self.runs_history: deque = deque(maxlen=self.history_size)
        self.wickets_history: deque = deque(maxlen=self.history_size)
        self.reset_candidate: Optional[ScoreState] = None
        self.reset_candidate_time = 0.0
        self.pending_change_time: Optional[float] = None
        self.flash_score: Optional[ScoreState] = None
        self.flash_time: Optional[float] = None

    def _record_stable_score(self, score: ScoreState, timestamp: float) -> None:
        """Update baseline stable score and chunk boundary telemetry."""
        if self.first_stable_score is None:
            self.first_stable_score = score
            self.first_stable_time = timestamp
        self.last_stable_score = score
        self.last_stable_time = timestamp
        if score.wickets >= 0:
            self.max_wickets_seen = max(self.max_wickets_seen, score.wickets)

    def observe_candidate(self, score: ScoreState, timestamp: float) -> None:
        """Record first sighting time of an incoming candidate score across celebration gaps."""
        if self.last_stable_score is not None and score != self.last_stable_score:
            if (
                self.flash_score == score
                and self.flash_time is not None
                and 0.0 <= (timestamp - self.flash_time) <= 25.0
            ):
                if self.pending_change_time is None:
                    self.pending_change_time = self.flash_time
            else:
                self.flash_score = score
                self.flash_time = timestamp
                if self.pending_change_time is None:
                    self.pending_change_time = timestamp
        else:
            self.flash_score = None
            self.flash_time = None

    def _get_median_score(self) -> Optional[ScoreState]:
        """Calculate median score from history buffer without dropping wickets to 0."""
        if len(self.runs_history) < self.history_size:
            return None
        median_runs = sorted(self.runs_history)[self.history_size // 2]
        valid_wickets = [w for w in self.wickets_history if w >= 0]
        if valid_wickets:
            median_wickets = sorted(valid_wickets)[len(valid_wickets) // 2]
        elif self.last_stable_score and self.last_stable_score.wickets >= 0:
            median_wickets = self.last_stable_score.wickets
        else:
            median_wickets = -1
        return ScoreState(median_runs, median_wickets)

    def _is_plausible(self, score: ScoreState) -> bool:
        """Basic sanity check for cricket score."""
        if score.runs < 0 or score.runs > 400:
            return False
        if score.wickets >= 0 and score.wickets > 10:
            return False
        return True

    def _create_event(self, event_type: str, old: ScoreState, new: ScoreState, timestamp: float) -> Dict:
        """Create event dictionary."""
        return {
            'type': event_type,
            'timestamp': timestamp,
            'score_before': str(old),
            'score_after': str(new),
            'description': f'Score: {old} → {new}',
            'runs_scored': new.runs - old.runs,
            'wickets_lost': new.wickets - old.wickets if old.wickets >= 0 and new.wickets >= 0 else 0,
        }

    def _detect_wicket(self, old: ScoreState, new: ScoreState, timestamp: float) -> Optional[Dict]:
        """
        Detect WICKET event (PRIORITY 1).
        
        Wicket detection is prioritized over runs because:
        - Wickets only increment by 1
        - Runs are often misread during wicket celebration animations
        - Wicket count is more reliable (single digit 0-10)
        """
        if old.wickets < 0 or new.wickets < 0:
            return None  # Can't detect wickets in runs-only mode
        
        wickets_diff = new.wickets - old.wickets
        
        # Wicket: exactly +1 wicket and never re-fire for an already-seen wicket count
        if wickets_diff == 1 and new.wickets > self.max_wickets_seen:
            return self._create_event('WICKET', old, new, timestamp)
        
        return None

    def _detect_boundary(self, old: ScoreState, new: ScoreState, timestamp: float) -> Optional[Dict]:
        """
        Detect FOUR or SIX from score delta (PRIORITY 2).
        
        Uses exact matching for FOUR (4) and fuzzy matching for SIX (5, 6, or 7)
        since OCR commonly misreads '6' as '5' or '8'.
        """
        runs_diff = new.runs - old.runs
        
        # FOUR
        if runs_diff == 4:
            return self._create_event('FOUR', old, new, timestamp)
        
        # SIX
        if runs_diff in (5, 6, 7):
            return self._create_event('SIX', old, new, timestamp)
        
        return None

    def get_last_wickets(self) -> Optional[int]:
        """Get last known wicket count for parse_score heuristic."""
        if self.last_stable_score and self.last_stable_score.wickets >= 0:
            return self.last_stable_score.wickets
        # Check history for valid wicket
        valid = [w for w in self.wickets_history if w >= 0]
        return valid[-1] if valid else None

    def coerce_all_out_score(self, score: Optional[ScoreState]) -> Optional[ScoreState]:
        """
        Promote a runs-only all-out readout (e.g. '138/9' -> '138') to 10 wickets.
        Broadcast overlays (NVPlay/FrogBox) routinely drop '/10' on all-out totals.
        """
        if (
            score is not None
            and score.wickets < 0
            and self.last_stable_score is not None
            and self.last_stable_score.wickets == 9
            and self.max_wickets_seen == 9
            and score.runs >= 10
            and -2 <= (score.runs - self.last_stable_score.runs) <= 6
        ):
            return ScoreState(score.runs, 10)
        return score

    def detect(self, score: ScoreState, timestamp: float, overs: Optional[Tuple[int, int]] = None) -> Optional[Dict]:
        """
        Process score reading and detect events.
        
        Event Priority:
        1. WICKET (wickets +1) - trumps all, runs often wrong during celebration
        2. SIX (runs +5/+6/+7) - fuzzy due to OCR '6' errors
        3. FOUR (runs +4) - exact match
        """
        if not score or not self._is_plausible(score):
            return None

        score = self.coerce_all_out_score(score)

        # Ignore ambiguous runs-only noise (e.g. stray "4" replay graphics) once real slash scores are active
        if self.last_stable_score is not None and self.last_stable_score.wickets >= 0 and score.wickets < 0:
            return None

        if overs:
            self.last_over = overs

        # Cooldown (still permit urgent +1 wicket if > 4s elapsed so quick consecutive wickets aren't missed)
        is_urgent_wicket = (
            self.last_stable_score is not None
            and score.wickets >= 0
            and self.last_stable_score.wickets >= 0
            and score.wickets == self.last_stable_score.wickets + 1
            and score.wickets > self.max_wickets_seen
            and (timestamp - self.last_event_time) >= 4.0
        )
        if not is_urgent_wicket and (timestamp - self.last_event_time) < self.cooldown:
            self.runs_history.append(score.runs)
            self.wickets_history.append(score.wickets)
            return None

        # Track earliest frame where the incoming reading diverges from baseline
        if self.last_stable_score is not None:
            if score != self.last_stable_score:
                if self.pending_change_time is None:
                    self.pending_change_time = timestamp
            else:
                self.pending_change_time = None

        # Fast 10th-wicket (all-out) confirmation: scoreboards often switch to match summary after 2s
        if (
            self.last_stable_score is not None
            and self.last_stable_score.wickets == 9
            and score.wickets == 10
            and 10 > self.max_wickets_seen
            and (
                (len(self.wickets_history) >= 1 and self.wickets_history[-1] == 10)
                or self.flash_score == score
            )
            and -4 <= (score.runs - self.last_stable_score.runs) <= self.MAX_WICKET_GAP_RUNS
        ):
            self.runs_history.append(score.runs)
            self.wickets_history.append(score.wickets)
            event_timestamp = self.pending_change_time if self.pending_change_time is not None else timestamp
            event = self._detect_wicket(self.last_stable_score, score, event_timestamp)
            if event:
                if overs:
                    event['overs'] = f"{overs[0]}.{overs[1]}"
                logger.info(f"[{self._format_time(event_timestamp)}] W WICKET: {self.last_stable_score} → {score}")
                self.last_event_time = timestamp
            self._record_stable_score(score, timestamp)
            self.reset_candidate = None
            self.pending_change_time = None
            self.flash_score = None
            self.flash_time = None
            return event

        self.runs_history.append(score.runs)
        self.wickets_history.append(score.wickets)
        stable = self._get_median_score()

        if not stable:
            return None

        # First stable score
        if self.last_stable_score is None:
            logger.info(f"📍 Initial score: {stable}")
            self._record_stable_score(stable, timestamp)
            self.pending_change_time = None
            return None

        if stable == self.last_stable_score:
            self.last_stable_time = timestamp
            return None

        event_timestamp = self.pending_change_time if self.pending_change_time is not None else timestamp
        runs_diff = stable.runs - self.last_stable_score.runs
        is_plausible_next_wicket = (
            self.last_stable_score.wickets >= 0
            and stable.wickets == self.last_stable_score.wickets + 1
            and stable.wickets > self.max_wickets_seen
        )

        # Minor OCR run-digit wobble (e.g. 125/2 -> 124/3) must still detect a genuine +1 wicket
        if runs_diff < 0:
            if is_plausible_next_wicket and runs_diff >= -4:
                event = self._detect_wicket(self.last_stable_score, stable, event_timestamp)
                if event:
                    if overs:
                        event['overs'] = f"{overs[0]}.{overs[1]}"
                    logger.info(f"[{self._format_time(event_timestamp)}] W WICKET: {self.last_stable_score} → {stable}")
                    self.last_event_time = timestamp
                self._record_stable_score(stable, timestamp)
                self.reset_candidate = None
                self.pending_change_time = None
                self.flash_score = None
                self.flash_time = None
                return event

            persistence_window = (
                self.CORRECTION_PERSISTENCE_SECONDS
                if (
                    runs_diff >= -4
                    and self.last_stable_score.wickets >= 0
                    and stable.wickets == self.last_stable_score.wickets
                )
                else self.RESET_PERSISTENCE_SECONDS
            )
            if self.reset_candidate == stable:
                if (timestamp - self.reset_candidate_time) >= persistence_window:
                    logger.info(f"🔄 Score reset: {self.last_stable_score} → {stable}")
                    if stable.wickets < self.last_stable_score.wickets or runs_diff < -4:
                        self.max_wickets_seen = -1
                    self._record_stable_score(stable, timestamp)
                    self.reset_candidate = None
                    self.pending_change_time = None
                    self.flash_score = None
                    self.flash_time = None
            else:
                self.reset_candidate = stable
                self.reset_candidate_time = timestamp
            return None

        self.reset_candidate = None

        # Reject implausible run jumps (allow slightly wider run gap only for a verified +1 wicket across missed overs)
        max_allowed_runs = self.MAX_WICKET_GAP_RUNS if is_plausible_next_wicket else self.MAX_RUNS_PER_BALL
        if runs_diff > max_allowed_runs:
            self._record_stable_score(stable, timestamp)
            self.pending_change_time = None
            self.flash_score = None
            self.flash_time = None
            return None

        # === EVENT DETECTION WITH PRIORITY ===
        event = None
        
        # PRIORITY 1: Wicket detection (trumps runs)
        event = self._detect_wicket(self.last_stable_score, stable, event_timestamp)
        
        # PRIORITY 2: Boundary detection (only if no wicket)
        if not event and runs_diff <= self.MAX_RUNS_PER_BALL:
            event = self._detect_boundary(self.last_stable_score, stable, event_timestamp)

        if event:
            emoji = {'WICKET': 'W', 'FOUR': '4', 'SIX': '6'}.get(event['type'], '*')
            if overs:
                event['overs'] = f"{overs[0]}.{overs[1]}"
            over_str = f" (Over: {overs[0]}.{overs[1]})" if overs else ""
            logger.info(f"[{self._format_time(event_timestamp)}] {emoji} {event['type']}: "
                       f"{self.last_stable_score} → {stable}{over_str}")
            self.last_event_time = timestamp

        self._record_stable_score(stable, timestamp)
        self.pending_change_time = None
        self.flash_score = None
        self.flash_time = None
        return event

    @staticmethod
    def _format_time(seconds: float) -> str:
        """Format seconds as HH:MM:SS."""
        h, m, s = int(seconds // 3600), int((seconds % 3600) // 60), int(seconds % 60)
        return f"{h:02d}:{m:02d}:{s:02d}"


# VIDEO PROCESSING
def auto_calibrate_roi(
    video_path: str,
    sample_timestamps: List[float] = None,
    use_gpu: bool = False,
    start_time: float = 0.0,
    end_time: Optional[float] = None,
) -> Optional[Dict]:
    """
    Automatically detect scoreboard ROI by scanning frames for score patterns.

    Samples frames within [start_time, end_time], searches the full frame (supports
    both top and bottom broadcast overlays), and clusters detections spatially so
    one-off overlay graphics don't override the persistent scoreboard.
    """
    logger.info("=" * 60)
    logger.info("🔍 AUTO-CALIBRATION MODE")
    logger.info("=" * 60)
    logger.info("Scanning video for scoreboard location...")

    video = cv2.VideoCapture(video_path)
    if not video.isOpened():
        raise ValueError(f"Cannot open video: {video_path}")

    fps = video.get(cv2.CAP_PROP_FPS) or 25.0
    total_frames = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = total_frames / fps if fps > 0 else 0.0

    window_start = max(0.0, float(start_time or 0.0))
    window_end = min(duration, float(end_time)) if end_time is not None else duration
    if window_end <= window_start:
        window_start, window_end = 0.0, duration
    span = max(1.0, window_end - window_start)

    if sample_timestamps is None:
        sample_timestamps = [
            window_start + span * p for p in (0.12, 0.28, 0.44, 0.60, 0.76, 0.88)
        ]

    logger.info(f"Video: {Path(video_path).name} ({duration/3600:.2f}h, window {window_start:.0f}s..{window_end:.0f}s)")
    logger.info(f"Sampling {len(sample_timestamps)} frames...")

    reader = _build_ocr_reader()

    # Match score patterns inside text tokens ("145/3", "145-3", "IND 145/3", "3/145")
    score_token_re = re.compile(r'(?<!\d)(\d{1,3}\s*[/\\|-]\s*\d{1,3})(?!\d)')
    overs_pattern = re.compile(r'^\d{1,2}\.\d$')

    score_detections = []
    overs_detections = []
    name_detections = []

    for ts in sample_timestamps:
        frame_idx = min(int(ts * fps), max(0, total_frames - 1))
        video.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ret, frame = video.read()

        if not ret:
            continue

        logger.info(f"   Scanning frame at {ts:.0f}s...")
        try:
            results = reader.readtext(frame, detail=1)
        except Exception as e:
            logger.warning(f"   OCR error: {e}")
            continue

        for detection in results:
            bbox, text, confidence = detection
            if confidence < 0.5:
                continue

            x_coords = [p[0] for p in bbox]
            y_coords = [p[1] for p in bbox]
            x1, x2 = int(min(x_coords)), int(max(x_coords))
            y1, y2 = int(min(y_coords)), int(max(y_coords))

            clean_text = text.strip().replace(' ', '')
            token_match = score_token_re.search(text.strip())
            parsed_score = parse_score(token_match.group(1)) if token_match else None

            if parsed_score is not None and parsed_score.wickets >= 0:
                logger.info(f"   Found score: '{text}' -> {parsed_score} at ({x1}, {y1}) conf={confidence:.2f}")
                score_detections.append({
                    'x': x1, 'y': y1, 'width': x2 - x1, 'height': y2 - y1,
                    'confidence': confidence, 'text': text, 'timestamp': ts,
                    'score': parsed_score,
                })
            elif overs_pattern.match(clean_text):
                logger.info(f"   Found overs: '{text}' at ({x1}, {y1}) conf={confidence:.2f}")
                overs_detections.append({
                    'x': x1, 'y': y1, 'width': x2 - x1, 'height': y2 - y1,
                    'confidence': confidence, 'text': text
                })
            else:
                text_upper = clean_text.upper()
                letter_count = sum(1 for c in text_upper if c.isalpha())
                if (
                    len(text_upper) >= 3
                    and letter_count >= len(text_upper) * 0.7
                    and not overs_pattern.match(clean_text)
                ):
                    name_detections.append({
                        'x': x1, 'y': y1, 'width': x2 - x1, 'height': y2 - y1,
                        'confidence': confidence, 'text': text
                    })

    video.release()

    if not score_detections:
        logger.warning("Could not detect score region automatically")
        return None

    # Cluster detections spatially so a persistent scoreboard beats one-off graphics
    clusters: List[List[Dict]] = []
    for det in score_detections:
        placed = False
        for cluster in clusters:
            anchor = cluster[0]
            if abs(det['x'] - anchor['x']) <= 50 and abs(det['y'] - anchor['y']) <= 35:
                cluster.append(det)
                placed = True
                break
        if not placed:
            clusters.append([det])

    best_cluster = max(
        clusters,
        key=lambda c: (
            len({d['timestamp'] for d in c}),
            sum(d['confidence'] for d in c),
        ),
    )
    best_score = max(best_cluster, key=lambda d: d['confidence'])

    # Pad horizontally to allow growth from 1-digit runs (e.g. 9/0) to 3 digits (245/10)
    # and keep enough margin around digits for RapidOCR's text detector
    pad_x = 24
    pad_y = 10
    min_x = min(d['x'] for d in best_cluster)
    min_y = min(d['y'] for d in best_cluster)
    max_x = max(d['x'] + d['width'] for d in best_cluster)
    max_y = max(d['y'] + d['height'] for d in best_cluster)
    score_roi = {
        'x': max(0, min_x - pad_x),
        'y': max(0, min_y - pad_y),
        'width': (max_x - min_x) + pad_x * 2,
        'height': (max_y - min_y) + pad_y * 2,
    }

    # Find overs near the score (usually below or beside)
    if overs_detections:
        score_center_y = best_score['y'] + best_score['height'] // 2
        closest_overs = min(
            overs_detections,
            key=lambda d: abs(d['y'] - score_center_y) + abs(d['x'] - best_score['x']) * 0.25,
        )
        overs_roi = {
            'x': max(0, closest_overs['x'] - pad_y),
            'y': max(0, closest_overs['y'] - pad_y),
            'width': closest_overs['width'] + pad_y * 2,
            'height': closest_overs['height'] + pad_y * 2,
        }
    else:
        overs_roi = {
            'x': score_roi['x'],
            'y': score_roi['y'] + score_roi['height'] + 5,
            'width': score_roi['width'],
            'height': 35,
        }

    # Find batsman name region (on same row as score)
    batsman_roi = None
    if name_detections:
        score_y = best_score['y']
        score_x = best_score['x']
        same_row_names = [d for d in name_detections if abs(d['y'] - score_y) < 20]
        if not same_row_names:
            same_row_names = [d for d in name_detections if abs(d['y'] - score_y) < 50]
        if same_row_names:
            right_names = [d for d in same_row_names if d['x'] > score_x]
            closest_name = min(right_names, key=lambda d: d['x']) if right_names else same_row_names[0]
            batsman_roi = {
                'x': max(0, closest_name['x'] - pad_y),
                'y': max(0, closest_name['y'] - pad_y),
                'width': 300,
                'height': closest_name['height'] + pad_y * 2,
            }

    if batsman_roi is None:
        batsman_roi = {
            'x': score_roi['x'] + score_roi['width'] + 20,
            'y': score_roi['y'],
            'width': 400,
            'height': score_roi['height'],
        }

    suggested_start = None
    timestamps_with_scores = [d.get('timestamp', 0) for d in score_detections if d.get('timestamp')]
    if timestamps_with_scores:
        earliest_ts = min(timestamps_with_scores)
        suggested_start = max(0, int(earliest_ts) - 60)

    result = {
        'score': score_roi,
        'overs': overs_roi,
        'batsman_name': batsman_roi,
        'confidence': best_score['confidence'],
        'suggested_start_time': suggested_start,
    }

    logger.info("-" * 60)
    logger.info("AUTO-CALIBRATION COMPLETE (%d cluster hits)", len(best_cluster))
    logger.info(f"   Score ROI: ({score_roi['x']}, {score_roi['y']}) {score_roi['width']}x{score_roi['height']}")
    logger.info(f"   Overs ROI: ({overs_roi['x']}, {overs_roi['y']}) {overs_roi['width']}x{overs_roi['height']}")
    return result


def calibrate_config_for_video(
    video_path: str,
    config: ScoreboardConfig,
    start_time: float = 0.0,
    end_time: Optional[float] = None,
) -> bool:
    """Apply auto-calibrated ROIs onto `config` unless custom ROIs were provided."""
    if getattr(config, 'custom_roi_provided', False):
        return False

    try:
        cal = auto_calibrate_roi(
            video_path,
            use_gpu=config.use_gpu,
            start_time=start_time,
            end_time=end_time,
        )
    except Exception as exc:
        logger.warning("Auto-calibration skipped due to error: %s", exc)
        return False

    if not cal:
        logger.warning("Auto-calibration found no scoreboard; keeping configured ROI defaults.")
        return False

    config.roi_x = cal['score']['x']
    config.roi_y = cal['score']['y']
    config.roi_width = cal['score']['width']
    config.roi_height = cal['score']['height']
    config.overs_roi_x = cal['overs']['x']
    config.overs_roi_y = cal['overs']['y']
    config.overs_roi_width = cal['overs']['width']
    config.overs_roi_height = cal['overs']['height']
    config.batsman_roi_x = cal['batsman_name']['x']
    config.batsman_roi_y = cal['batsman_name']['y']
    config.batsman_roi_width = cal['batsman_name']['width']
    config.batsman_roi_height = cal['batsman_name']['height']
    return True


def visualize_roi(video_path: str, config: ScoreboardConfig, timestamp: float = 0.0) -> str:
    """Draw ROI boxes on a single frame for calibration verification."""
    logger.info("=" * 60)
    logger.info("🔍 ROI VISUALIZATION MODE")
    logger.info("=" * 60)

    video = cv2.VideoCapture(video_path)
    if not video.isOpened():
        raise ValueError(f"Cannot open video: {video_path}")

    fps = video.get(cv2.CAP_PROP_FPS)
    total_frames = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
    frame_idx = min(int(timestamp * fps), total_frames - 1)
    
    logger.info(f"Video: {Path(video_path).name} | FPS: {fps:.0f} | Total frames: {total_frames}")
    logger.info(f"Reading frame at timestamp {timestamp}s (frame {frame_idx}/{total_frames})")
    
    video.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
    ret, frame = video.read()
    video.release()

    if not ret:
        raise ValueError(f"Cannot read frame at {timestamp}s")

    height, width = frame.shape[:2]
    logger.info(f"Frame dimensions: {width}x{height}")
    
    # Use ROI coordinates directly (no scaling)
    score_x = config.roi_x
    score_y = config.roi_y
    score_w = config.roi_width
    score_h = config.roi_height
    
    overs_x = config.overs_roi_x
    overs_y = config.overs_roi_y
    overs_w = config.overs_roi_width
    overs_h = config.overs_roi_height
    
    batsman_x = config.batsman_roi_x
    batsman_y = config.batsman_roi_y
    batsman_w = config.batsman_roi_width
    batsman_h = config.batsman_roi_height
    
    logger.info(f"Score ROI: ({score_x}, {score_y}) to ({score_x + score_w}, {score_y + score_h})")
    logger.info(f"Overs ROI: ({overs_x}, {overs_y}) to ({overs_x + overs_w}, {overs_y + overs_h})")

    # Validate ROI bounds
    if score_y + score_h > height or score_x + score_w > width:
        logger.warning(f"Score ROI partially outside frame bounds! Frame: {width}x{height}")
    if overs_y + overs_h > height or overs_x + overs_w > width:
        logger.warning(f"Overs ROI partially outside frame bounds! Frame: {width}x{height}")

    # Draw Score ROI (green)
    pt1_score = (score_x, score_y)
    pt2_score = (score_x + score_w, score_y + score_h)
    cv2.rectangle(frame, pt1_score, pt2_score, (0, 255, 0), 3)
    cv2.putText(frame, "SCORE", (score_x, max(10, score_y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)

    # Draw Overs ROI (blue)
    pt1_overs = (overs_x, overs_y)
    pt2_overs = (overs_x + overs_w, overs_y + overs_h)
    cv2.rectangle(frame, pt1_overs, pt2_overs, (255, 0, 0), 3)
    cv2.putText(frame, "OVERS", (overs_x, max(10, overs_y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 0, 0), 2)

    # Draw Batsman Name ROI (yellow) - only if configured (non-zero coordinates)
    if config.batsman_roi_x > 0 or config.batsman_roi_y > 0:
        pt1_batsman = (batsman_x, batsman_y)
        pt2_batsman = (batsman_x + batsman_w, batsman_y + batsman_h)
        cv2.rectangle(frame, pt1_batsman, pt2_batsman, (0, 255, 255), 3)
        cv2.putText(frame, "BATSMAN", (batsman_x, max(10, batsman_y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
        logger.info(f"Batsman ROI: ({batsman_x}, {batsman_y}) to ({batsman_x + batsman_w}, {batsman_y + batsman_h})")
    else:
        logger.warning("Batsman Name ROI not configured (x=0, y=0). Set --batsman-roi-x/y to enable player attribution.")

    # Draw Bowler Name ROI (magenta/pink) - only if configured
    if config.bowler_roi_x > 0 or config.bowler_roi_y > 0:
        bowler_x = config.bowler_roi_x
        bowler_y = config.bowler_roi_y
        bowler_w = config.bowler_roi_width
        bowler_h = config.bowler_roi_height
        pt1_bowler = (bowler_x, bowler_y)
        pt2_bowler = (bowler_x + bowler_w, bowler_y + bowler_h)
        cv2.rectangle(frame, pt1_bowler, pt2_bowler, (255, 0, 255), 3)
        cv2.putText(frame, "BOWLER", (bowler_x, max(10, bowler_y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 0, 255), 2)
        logger.info(f"Bowler ROI: ({bowler_x}, {bowler_y}) to ({bowler_x + bowler_w}, {bowler_y + bowler_h})")

    # Draw frame dimensions text at bottom
    cv2.putText(frame, f"Frame: {width}x{height}", (10, height - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)

    output_path = "roi_check.jpg"
    cv2.imwrite(output_path, frame)
    logger.info(f"Saved: {output_path}")
    logger.info(f"   Green box (SCORE): ({score_x}, {score_y}) {score_w}x{score_h}")
    logger.info(f"   Blue box (OVERS):  ({overs_x}, {overs_y}) {overs_w}x{overs_h}")
    if config.batsman_roi_x > 0 or config.batsman_roi_y > 0:
        logger.info(f"   Yellow box (BATSMAN): ({batsman_x}, {batsman_y}) {batsman_w}x{batsman_h}")
    if config.bowler_roi_x > 0 or config.bowler_roi_y > 0:
        logger.info(f"   Magenta box (BOWLER): ({config.bowler_roi_x}, {config.bowler_roi_y}) {config.bowler_roi_width}x{config.bowler_roi_height}")
    return output_path


def process_video_optimized(video_path: str, config: ScoreboardConfig,
                           sample_interval: float = 1.0,
                           min_confidence: float = 0.4,
                           auto_parallel: bool = True,
                           cancel_event=None,
                           executor_callback=None,
                           progress_callback=None) -> List[Dict]:
    """
    Smart wrapper that auto-selects optimal processing mode based on effective scan duration.
    """
    _raise_if_cancelled(cancel_event)
    duration = VideoChunker._get_video_duration(video_path)
    start_t = float(getattr(config, 'start_time', 0.0) or 0.0)
    end_t = getattr(config, 'end_time', None)

    if duration is None:
        logger.warning("Could not determine video duration, using sequential mode")
        calibrate_config_for_video(video_path, config, start_time=start_t, end_time=end_t)
        return process_video(
            video_path, config, sample_interval, None, False, min_confidence,
            cancel_event=cancel_event, progress_callback=progress_callback,
        )

    effective_end = min(duration, float(end_t)) if end_t is not None else duration
    effective_duration = max(0.0, effective_end - start_t)

    # Use parallel processing for any scan window > 2 minutes (120s)
    if auto_parallel and effective_duration > 120:
        worker_count = min(6, max(2, (os.cpu_count() or 4) - 2))
        chunk_duration = 120 if effective_duration >= 600 else max(60, int(math.ceil(effective_duration / worker_count)))
        # Only re-encode when video height > 1080p (720p/1080p sources decode natively faster & sharper)
        src_height = 0
        try:
            cap_probe = cv2.VideoCapture(video_path)
            if cap_probe.isOpened():
                src_height = int(cap_probe.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            cap_probe.release()
        except Exception:
            src_height = 0
        should_preprocess = src_height > 1080
        logger.info(
            f"Scan window duration: {effective_duration/60:.1f}min - Using PARALLEL mode "
            f"({worker_count} workers, {chunk_duration}s chunks, preprocess={should_preprocess}, height={src_height})"
        )
        return process_video_parallel(
            video_path, config,
            sample_interval=sample_interval,
            min_confidence=min_confidence,
            num_workers=worker_count,
            chunk_duration=chunk_duration,
            preprocess=should_preprocess,
            use_optimization=True,
            cancel_event=cancel_event,
            executor_callback=executor_callback,
            progress_callback=progress_callback,
        )
    else:
        logger.info(f"Scan window duration: {effective_duration/60:.1f}min - Using SEQUENTIAL mode")
        calibrate_config_for_video(video_path, config, start_time=start_t, end_time=end_t)
        return process_video(
            video_path, config, sample_interval, None, False, min_confidence,
            cancel_event=cancel_event, progress_callback=progress_callback,
        )


def _step_score_confirmation(
    detector: EventDetector,
    score: Optional[ScoreState],
    should_run_ocr: bool,
    timestamp: float,
    overs: Optional[Tuple[int, int]],
    last_valid_score: Optional[ScoreState],
    candidate_score: Optional[ScoreState],
    candidate_count: int,
) -> Tuple[Optional[Dict], Optional[ScoreState], Optional[ScoreState], int, bool]:
    """
    Shared 2-frame confirmation step used across chunked, sequential, and streaming loops.
    - When OCR ran and succeeded: updates `last_valid_score` and advances confirmation.
    - When OCR was skipped (frame pixels identical): repeats `last_valid_score` to confirm steady state.
    - When OCR ran and failed (overlay hidden/garbled): resets candidate confirmation without fabricating hits.
    """
    if score is not None:
        score = detector.coerce_all_out_score(score)
        last_valid_score = score
        effective_score = score
        ocr_ok = True
    elif not should_run_ocr:
        effective_score = last_valid_score
        ocr_ok = False
    else:
        return None, last_valid_score, None, 0, False

    if effective_score is None:
        return None, last_valid_score, candidate_score, candidate_count, ocr_ok

    if candidate_score == effective_score:
        candidate_count += 1
        event = detector.detect(effective_score, timestamp, overs) if candidate_count >= 2 else None
        return event, last_valid_score, candidate_score, candidate_count, ocr_ok

    detector.observe_candidate(effective_score, timestamp)
    return None, last_valid_score, effective_score, 1, ocr_ok


_WORKER_READER_CACHE: Dict[Tuple, OCRScoreReader] = {}


def _get_worker_reader(config: ScoreboardConfig) -> OCRScoreReader:
    """Reuse a single RapidOCR engine instance per worker process across multiple chunks."""
    key = (
        config.roi_x, config.roi_y, config.roi_width, config.roi_height,
        config.overs_roi_x, config.overs_roi_y, config.overs_roi_width, config.overs_roi_height,
        config.use_gpu,
    )
    reader = _WORKER_READER_CACHE.get(key)
    if reader is None:
        reader = OCRScoreReader(config, use_gpu=config.use_gpu)
        _WORKER_READER_CACHE[key] = reader
    return reader

# OPTIMIZED PARALLEL PROCESSING FUNCTIONS
def process_chunk_worker(chunk: Dict, config: ScoreboardConfig, 
                        sample_interval: float, min_confidence: float,
                        use_optimization: bool = True) -> Tuple[List[Dict], Dict]:
    """
    Worker function to process a single video chunk.
    Designed to be called by ProcessPoolExecutor.
    
    Args:
        chunk: Chunk metadata (start_time, end_time, video_path)
        config: Scoreboard configuration
        sample_interval: Frame sampling interval
        min_confidence: OCR confidence threshold
        use_optimization: Enable frame change detection
        
    Returns:
        Tuple of (events_list, metrics_dict)
    """
    chunk_id = chunk['chunk_id']
    start_time = chunk['start_time']
    end_time = chunk['end_time']
    video_path = chunk['video_path']
    
    chunk_start_clock = time.time()
    
    logger.info(f"Chunk {chunk_id}: Processing {start_time:.1f}s - {end_time:.1f}s")
    
    # Reuse RapidOCR engine across chunks in the same worker process
    reader = _get_worker_reader(config)
    detector = EventDetector()
    change_detector = FrameChangeDetector() if use_optimization else None
    
    events = []
    stats = {'success': 0, 'fail': 0, 'skipped': 0, 'ocr_calls': 0}
    last_valid_score = None
    candidate_score, candidate_count = None, 0
    
    # Use streaming mode for efficient chunk processing
    video = cv2.VideoCapture(video_path)
    if not video.isOpened():
        logger.error(f"Cannot open video for chunk {chunk_id}")
        return [], stats
    
    fps = video.get(cv2.CAP_PROP_FPS)
    frame_skip = max(1, int(fps * sample_interval))
    
    # Seek to chunk start
    start_frame = int(start_time * fps)
    end_frame = int(end_time * fps)
    video.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
    
    frame_count = start_frame
    processed = 0
    
    try:
        while frame_count < end_frame:
            if not video.grab():
                break

            if (frame_count - start_frame) % frame_skip == 0:
                ret, frame = video.retrieve()
                if not ret:
                    break
                raw_msec = video.get(cv2.CAP_PROP_POS_MSEC)
                timestamp = (raw_msec / 1000.0) if raw_msec > 0 else (frame_count / fps)
                processed += 1
                
                # Extract ROI
                roi = reader.extract_score_roi(frame, None)
                if roi is None:
                    stats['fail'] += 1
                    frame_count += 1
                    continue
                
                # Check if frame changed (skip redundant OCR)
                should_run_ocr = True
                if change_detector and use_optimization:
                    should_run_ocr = change_detector.has_changed(roi)
                    if not should_run_ocr:
                        stats['skipped'] += 1
                
                score, conf, text = None, 0.0, "<skipped>"
                
                if should_run_ocr:
                    stats['ocr_calls'] += 1
                    prev_wickets = detector.get_last_wickets()
                    raw_roi = reader.extract_raw_score_roi(frame)
                    score, conf, text = reader.read_score(roi, min_confidence, prev_wickets, raw_roi=raw_roi)

                # Read overs (less frequently)
                overs = None
                if should_run_ocr and processed % 3 == 0:
                    overs_roi = reader.extract_overs_roi(frame, None)
                    if overs_roi is not None:
                        overs = reader.read_overs(overs_roi)

                if score is not None:
                    stats['success'] += 1
                else:
                    stats['fail'] += 1

                event, last_valid_score, candidate_score, candidate_count, _ = _step_score_confirmation(
                    detector, score, should_run_ocr, timestamp, overs,
                    last_valid_score, candidate_score, candidate_count,
                )
                if event:
                    events.append(event)
                elif (
                    candidate_count == 1
                    and candidate_score is not None
                    and candidate_score.wickets == 10
                    and detector.last_stable_score is not None
                    and detector.last_stable_score.wickets == 9
                    and frame_skip > 1
                ):
                    peek_frames = max(1, min(frame_skip - 1, int(fps * 0.4)))
                    for _ in range(peek_frames):
                        if not video.grab():
                            break
                        frame_count += 1
                    if frame_count < end_frame:
                        p_ret, p_frame = video.retrieve()
                        if p_ret:
                            p_roi = reader.extract_score_roi(p_frame, None)
                            if p_roi is not None:
                                p_raw = reader.extract_raw_score_roi(p_frame)
                                p_score, _, _ = reader.read_score(
                                    p_roi, min_confidence, detector.get_last_wickets(), raw_roi=p_raw
                                )
                                p_msec = video.get(cv2.CAP_PROP_POS_MSEC)
                                p_ts = (p_msec / 1000.0) if p_msec > 0 else (frame_count / fps)
                                p_ev, last_valid_score, candidate_score, candidate_count, _ = _step_score_confirmation(
                                    detector, p_score, True, p_ts, overs,
                                    last_valid_score, candidate_score, candidate_count,
                                )
                                if p_ev:
                                    events.append(p_ev)
            
            frame_count += 1
        
    finally:
        video.release()
    
    elapsed = time.time() - chunk_start_clock
    
    # Log chunk metrics
    logger.info(f"Chunk {chunk_id} complete: {elapsed:.1f}s | "
               f"{processed} frames | {stats['ocr_calls']} OCR | "
               f"{stats['skipped']} skipped | {len(events)} events")
    
    stats['chunk_id'] = chunk_id
    stats['elapsed'] = elapsed
    stats['processed_frames'] = processed
    stats['first_stable_score'] = detector.first_stable_score
    stats['first_stable_time'] = detector.first_stable_time
    stats['last_stable_score'] = detector.last_stable_score
    stats['last_stable_time'] = detector.last_stable_time

    return events, stats


def process_video_parallel(video_path: str, config: ScoreboardConfig,
                          sample_interval: float = 1.0,
                          min_confidence: float = 0.4,
                          num_workers: int = 4,
                          chunk_duration: int = 600,
                          preprocess: bool = True,
                          use_optimization: bool = True,
                          cancel_event=None,
                          executor_callback=None,
                          progress_callback=None) -> List[Dict]:
    """
    OPTIMIZED: Process video using parallel chunk processing with optimizations.
    """
    _raise_if_cancelled(cancel_event)
    perf_logger = PerformanceLogger()
    perf_logger.start_pipeline()

    trim_start = float(config.start_time or 0.0)
    trim_end = float(config.end_time) if getattr(config, 'end_time', None) is not None else None
    # Allow a 3s confirmation tail past trim_end so events near the end confirm reliably before filtering
    scan_trim_end = (trim_end + 3.0) if trim_end is not None else None

    # Step 1: Optional preprocessing
    processed_video = video_path
    timestamp_offset = 0.0
    if preprocess:
        logger.info("Step 1: Preprocessing video...")
        temp_dir = Path(tempfile.gettempdir()) / "cricket_ocr"
        temp_dir.mkdir(parents=True, exist_ok=True)

        preprocessed_path = str(temp_dir / f"preprocessed_{Path(video_path).stem}_{uuid.uuid4().hex[:8]}.mp4")
        processed_video = VideoPreprocessor.preprocess_video(
            video_path, preprocessed_path,
            target_height=720,
            target_fps=15,
            trim_start=trim_start,
            trim_end=scan_trim_end,
            cancel_event=cancel_event,
        )
        if processed_video != video_path:
            timestamp_offset = trim_start

    _raise_if_cancelled(cancel_event)
    # Auto-calibrate ROI against the preprocessed (720p) video if no custom ROI was supplied
    calibrate_config_for_video(
        processed_video,
        config,
        start_time=0.0 if timestamp_offset else trim_start,
        end_time=((trim_end - trim_start) if (timestamp_offset and trim_end is not None) else trim_end),
    )
    _raise_if_cancelled(cancel_event)

    # Step 2: Create chunks
    logger.info(f"Step 2: Creating chunks ({chunk_duration}s each)...")
    chunker = VideoChunker(chunk_duration_sec=chunk_duration)
    if timestamp_offset:
        # processed_video was trimmed to [trim_start, scan_trim_end] and now starts at 0
        chunker_start = 0.0
        chunker_end = (scan_trim_end - trim_start) if scan_trim_end is not None else None
    else:
        chunker_start = trim_start
        chunker_end = scan_trim_end
    chunks = chunker.create_chunks(processed_video, start_time=chunker_start, end_time=chunker_end)
    
    # Step 3: Process chunks in parallel
    logger.info(f"⚡ Step 3: Processing {len(chunks)} chunks with {num_workers} workers...")
    
    all_events = []
    all_stats = []
    
    try:
        with ProcessPoolExecutor(max_workers=num_workers) as executor:
            if executor_callback is not None:
                executor_callback(executor)
            futures = {
                executor.submit(
                    process_chunk_worker, chunk, config,
                    sample_interval, min_confidence, use_optimization
                ): chunk['chunk_id']
                for chunk in chunks
            }

            for future in as_completed(futures):
                _raise_if_cancelled(cancel_event)
                chunk_id = futures[future]
                try:
                    events, stats = future.result()
                    all_events.extend(events)
                    all_stats.append(stats)

                    perf_logger.log_chunk_complete(
                        chunk_id, stats['elapsed'],
                        stats['processed_frames'],
                        stats['ocr_calls'],
                        len(events)
                    )
                    if progress_callback is not None and chunks:
                        pct = min(99, int(len(all_stats) * 100 / len(chunks)))
                        frames_done = sum(s.get('processed_frames', 0) for s in all_stats)
                        progress_callback(pct, frames_done)
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCancelledError("Highlight generation cancelled by user") from exc
                    logger.error(f"Chunk {chunk_id} failed: {exc}")
    finally:
        if preprocess and processed_video != video_path:
            try:
                Path(processed_video).unlink(missing_ok=True)
            except Exception:
                pass

    _raise_if_cancelled(cancel_event)
    # Correct timestamps back to the original (untrimmed) video's timeline
    if timestamp_offset:
        for event in all_events:
            event['timestamp'] += timestamp_offset
        for st in all_stats:
            if st.get('first_stable_time') is not None:
                st['first_stable_time'] += timestamp_offset
            if st.get('last_stable_time') is not None:
                st['last_stable_time'] += timestamp_offset

    # Step 4: Sort events by timestamp (chunks may complete out of order)
    all_events.sort(key=lambda e: e['timestamp'])

    # Remove duplicate events at chunk boundaries (30s overlap)
    all_events = remove_duplicate_events(all_events, time_window=25.0)
    # Recover wickets that fell across chunk gaps while the scoreboard was hidden
    all_events = recover_cross_chunk_wickets(all_events, all_stats)
    # Reconcile cross-chunk false resets and duplicate wickets
    all_events = reconcile_chunk_events(all_events)
    if trim_start > 0 or trim_end is not None:
        all_events = [
            e for e in all_events
            if e['timestamp'] >= trim_start and (trim_end is None or e['timestamp'] <= trim_end)
        ]
    
    # Calculate aggregate stats
    total_frames = sum(s['processed_frames'] for s in all_stats)
    total_ocr = sum(s['ocr_calls'] for s in all_stats)
    total_skipped = sum(s['skipped'] for s in all_stats)
    
    perf_logger.total_frames = total_frames
    perf_logger.ocr_calls = total_ocr
    perf_logger.skipped_frames = total_skipped
    
    perf_logger.log_pipeline_complete(len(all_events))
    return all_events


def remove_duplicate_events(events: List[Dict], time_window: float = 25.0) -> List[Dict]:
    """
    Remove duplicate events that occur within time_window (chunk overlap handling).
    
    Args:
        events: List of events sorted by timestamp
        time_window: Time window for considering events as duplicates
        
    Returns:
        Deduplicated event list
    """
    if not events:
        return []
    
    unique_events = [events[0]]
    
    for event in events[1:]:
        is_duplicate = False
        
        for prev_event in unique_events[-3:]:  # Check last 3 events only
            time_diff = abs(event['timestamp'] - prev_event['timestamp'])
            
            if time_diff < time_window and event['type'] == prev_event['type']:
                ev_after = parse_score(str(event.get('score_after', '')))
                prev_after = parse_score(str(prev_event.get('score_after', '')))
                distinct_scores = (
                    time_diff >= 10.0
                    and ev_after is not None
                    and prev_after is not None
                    and (
                        (event['type'] in ('FOUR', 'SIX') and ev_after.runs - prev_after.runs >= 4)
                        or (event['type'] == 'WICKET' and prev_after.wickets >= 0 and ev_after.wickets == prev_after.wickets + 1)
                    )
                )
                if not distinct_scores:
                    is_duplicate = True
                    break
        
        if not is_duplicate:
            unique_events.append(event)
    
    duplicates_removed = len(events) - len(unique_events)
    if duplicates_removed > 0:
        logger.info(f"Removed {duplicates_removed} duplicate events at chunk boundaries")
    
    return unique_events


def recover_cross_chunk_wickets(events: List[Dict], chunk_stats: List[Dict]) -> List[Dict]:
    """
    Recover genuine +1 wickets missed when the scoreboard was hidden across a chunk boundary
    (previous chunk ended at N wickets and next chunk's first readable scoreboard is N+1 wickets).
    """
    valid_stats = sorted(
        [
            s for s in (chunk_stats or [])
            if s.get('first_stable_score') is not None
            and s.get('last_stable_score') is not None
            and s.get('first_stable_time') is not None
            and s.get('last_stable_time') is not None
        ],
        key=lambda s: s.get('chunk_id', 0),
    )
    if len(valid_stats) < 2:
        return events

    recovered = list(events)
    for prev_s, curr_s in zip(valid_stats, valid_stats[1:]):
        old: ScoreState = prev_s['last_stable_score']
        new: ScoreState = curr_s['first_stable_score']
        if old.wickets < 0 or new.wickets != old.wickets + 1:
            continue
        runs_diff = new.runs - old.runs
        if runs_diff < -4 or runs_diff > EventDetector.MAX_WICKET_GAP_RUNS:
            continue

        prev_t = float(prev_s['last_stable_time'])
        curr_t = float(curr_s['first_stable_time'])
        lo_t, hi_t = min(prev_t, curr_t) - 30.0, max(prev_t, curr_t) + 30.0

        already_detected = any(
            ev.get('type') == 'WICKET'
            and (
                (lo_t <= float(ev.get('timestamp', -1.0)) <= hi_t)
                or (
                    (af := parse_score(str(ev.get('score_after', '')))) is not None
                    and af.wickets == new.wickets
                    and abs(af.runs - new.runs) <= 30
                )
            )
            for ev in recovered
        )
        if already_detected:
            continue

        est_ts = max(min(prev_t, curr_t), curr_t - 5.0)
        logger.info("Recovered cross-chunk WICKET (%s -> %s) at %.1fs", old, new, est_ts)
        recovered.append({
            'type': 'WICKET',
            'timestamp': est_ts,
            'score_before': str(old),
            'score_after': str(new),
            'description': f'Score: {old} → {new}',
            'runs_scored': runs_diff,
            'wickets_lost': 1,
        })

    recovered.sort(key=lambda e: e['timestamp'])
    return recovered


def reconcile_chunk_events(events: List[Dict]) -> List[Dict]:
    """
    Prune cross-chunk false resets (e.g. chunk-start '1/0 -> 1/1' glitches) and
    duplicate wicket transitions while preserving genuine second-innings resets.
    """
    if not events:
        return []

    reconciled: List[Dict] = []
    confirmed_runs: Optional[int] = None
    confirmed_wickets: Optional[int] = None

    for idx, ev in enumerate(events):
        before = parse_score(str(ev.get('score_before', '')))
        after = parse_score(str(ev.get('score_after', '')))
        if before is None or after is None:
            reconciled.append(ev)
            continue

        # Detect temporary upward OCR spike (e.g. '213/0 -> 213/1' while innings is at 9 -> 55)
        if confirmed_runs is not None and before.runs > confirmed_runs + 60:
            returns_below_spike = any(
                (
                    (lb := parse_score(str(later.get('score_before', '')))) is not None
                    and lb.runs < before.runs - 40
                )
                for later in events[idx + 1:idx + 7]
            )
            if returns_below_spike:
                logger.info(
                    "Pruned upward OCR outlier %s (%s -> %s) at %.1fs",
                    ev.get('type'), before, after, ev.get('timestamp', 0.0),
                )
                continue

        # Detect temporary regression (score dropped well below confirmed innings total)
        if confirmed_runs is not None and before.runs + 10 < confirmed_runs:
            returns_to_innings = False
            for later in events[idx + 1:idx + 7]:
                later_before = parse_score(str(later.get('score_before', '')))
                later_after = parse_score(str(later.get('score_after', '')))
                if (later_before and later_before.runs >= confirmed_runs - 5) or (
                    later_after and later_after.runs >= confirmed_runs - 5
                ):
                    returns_to_innings = True
                    break

            if returns_to_innings:
                logger.info(
                    "Pruned cross-chunk false reset event %s (%s -> %s) at %.1fs",
                    ev.get('type'), before, after, ev.get('timestamp', 0.0),
                )
                continue

            # Genuine innings change
            confirmed_runs = None
            confirmed_wickets = None

        if (
            ev.get('type') == 'WICKET'
            and confirmed_wickets is not None
            and after.wickets >= 0
            and after.wickets <= confirmed_wickets
        ):
            logger.info(
                "Pruned duplicate wicket event (%s -> %s) at %.1fs",
                before, after, ev.get('timestamp', 0.0),
            )
            continue

        reconciled.append(ev)
        confirmed_runs = after.runs if confirmed_runs is None else max(confirmed_runs, after.runs)
        if after.wickets >= 0:
            confirmed_wickets = (
                after.wickets if confirmed_wickets is None else max(confirmed_wickets, after.wickets)
            )

    return reconciled


# ORIGINAL PROCESSING FUNCTIONS 
def process_video(video_path: str, config: ScoreboardConfig, sample_interval: float = 1.0, max_frames: Optional[int] = None, debug_mode: bool = False, min_confidence: float = 0.4, cancel_event=None, progress_callback=None) -> List[Dict]:
    """Process video to detect cricket events."""
    _raise_if_cancelled(cancel_event)
    logger.info("=" * 60)
    logger.info("CRICKET HIGHLIGHT DETECTION")
    logger.info("=" * 60)

    reader = OCRScoreReader(config, use_gpu=config.use_gpu)
    detector = EventDetector()
    change_detector = FrameChangeDetector()
    events = []

    debug_dir = Path("debug_frames") if debug_mode else None
    if debug_dir:
        debug_dir.mkdir(exist_ok=True)
        logger.info(f"Debug output: {debug_dir}/")

    video = cv2.VideoCapture(video_path)
    if not video.isOpened():
        raise ValueError(f"Cannot open video: {video_path}")

    fps = video.get(cv2.CAP_PROP_FPS)
    total_frames = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
    frame_skip = max(1, int(fps * sample_interval))
    frames_to_process = min(total_frames // frame_skip, max_frames or float('inf'))

    logger.info(f"Video: {Path(video_path).name} ({total_frames/fps/3600:.1f}h, {fps:.0f}fps)")
    logger.info(f"Sampling: every {sample_interval}s (~{int(frames_to_process)} frames)")
    logger.info(f"Confidence threshold: {min_confidence}")

    # Seek to start time
    start_time = config.start_time
    if start_time > 0:
        video.set(cv2.CAP_PROP_POS_FRAMES, int(start_time * fps))
        logger.info(f"Starting from {start_time}s ({start_time/3600:.2f}h)")

    frame_count = int(start_time * fps) if start_time > 0 else 0
    processed = 0
    stats = {'success': 0, 'fail': 0, 'low_conf': 0}
    last_valid_score = None
    candidate_score, candidate_count = None, 0
    
    # === DELTA-BASED PLAYER TRACKING ===
    # Track previous batsmen state to detect whose score increased
    prev_batsmen: Optional[Tuple[BatsmanState, BatsmanState]] = (None, None)
    current_batsmen: Optional[Tuple[BatsmanState, BatsmanState]] = (None, None)
    batsman_read_counter = 0
    batsman_read_interval = 2  # Read batsmen details every 2 successful score reads

    end_time = getattr(config, 'end_time', None)
    scan_end = (float(end_time) + 3.0) if end_time is not None else None

    try:
        while True:
            _raise_if_cancelled(cancel_event)
            if scan_end is not None and (frame_count / fps) >= scan_end:
                logger.info(f"Reached end_time cutoff ({end_time}s), stopping scan")
                break

            if not video.grab():
                break

            if frame_count % frame_skip == 0:
                ret, frame = video.retrieve()
                if not ret:
                    break
                raw_msec = video.get(cv2.CAP_PROP_POS_MSEC)
                timestamp = (raw_msec / 1000.0) if raw_msec > 0 else (frame_count / fps)
                processed += 1

                debug_path = str(debug_dir / f"frame_{processed:05d}") if debug_mode and processed % 10 == 0 else None

                # Get previous wickets for parse_score heuristic
                prev_wickets = detector.get_last_wickets()

                # Read score with pixel-diff skipping and raw-crop fallback
                roi = reader.extract_score_roi(frame, debug_path)
                should_run_ocr = True
                if roi is not None:
                    should_run_ocr = change_detector.has_changed(roi)

                if roi is None:
                    score, conf, text = (None, 0.0, "<no ROI>")
                    should_run_ocr = True
                elif not should_run_ocr:
                    score, conf, text = (None, 0.0, "<skipped>")
                else:
                    raw_roi = reader.extract_raw_score_roi(frame)
                    score, conf, text = reader.read_score(
                        roi, min_confidence, prev_wickets, raw_roi=raw_roi
                    )

                if score is None and 0 < conf < min_confidence:
                    stats['low_conf'] += 1

                # Read overs periodically only when OCR ran
                overs = None
                if should_run_ocr and processed % 3 == 0:
                    overs_roi = reader.extract_overs_roi(frame, debug_path)
                    overs = reader.read_overs(overs_roi) if overs_roi is not None else None

                # Value persistence & batsmen tracking
                if score:
                    stats['success'] += 1
                    batsman_read_counter += 1
                    if batsman_read_counter >= batsman_read_interval:
                        batsman_read_counter = 0
                        batsman_roi = reader.extract_batsman_name_roi(frame)
                        if batsman_roi is not None:
                            try:
                                results = reader.reader.readtext(batsman_roi, detail=0, paragraph=True)
                                if results:
                                    raw_text = ' '.join(results)
                                    prev_batsmen = current_batsmen
                                    current_batsmen = parse_batsmen_details(raw_text)
                                    if current_batsmen[0]:
                                        logger.debug(f"   Batsmen: {current_batsmen[0]} | {current_batsmen[1]}")
                            except Exception as e:
                                logger.debug(f"   Error reading batsmen details: {e}")
                elif should_run_ocr:
                    stats['fail'] += 1

                logger.debug(f"Frame {processed}: '{text}' conf={conf:.2f} → {score}")

                # 2-frame confirmation (preserves steady state when scoreboard pixels are unchanged)
                event, last_valid_score, candidate_score, candidate_count, _ = _step_score_confirmation(
                    detector, score, should_run_ocr, timestamp, overs,
                    last_valid_score, candidate_score, candidate_count,
                )
                if event:
                    detected_player = 'Unknown'
                    if (current_batsmen[0] is not None and
                        prev_batsmen[0] is not None and
                        current_batsmen[0] != prev_batsmen[0]):
                        b1_new, b2_new = current_batsmen
                        b1_old, b2_old = prev_batsmen
                        diff1 = b1_new.runs - b1_old.runs
                        diff2 = b2_new.runs - b2_old.runs
                        runs_scored = event.get('runs_scored', 0)
                        if diff1 >= runs_scored - 1 and diff1 > 0:
                            detected_player = b1_new.name
                        elif diff2 >= runs_scored - 1 and diff2 > 0:
                            detected_player = b2_new.name
                    if detected_player == 'Unknown' and current_batsmen[0]:
                        detected_player = current_batsmen[0].name
                    event['batsman'] = detected_player
                    events.append(event)

                # Progress
                if progress_callback is not None and processed % 10 == 0:
                    denom = max(int(frames_to_process) if frames_to_process != float('inf') else 1, 1)
                    pct = min(99, int(processed * 100 / denom))
                    progress_callback(pct, processed)

                if processed % 100 == 0:
                    rate = stats['success'] / processed * 100
                    logger.info(f"Progress: {processed}/{int(frames_to_process)} | OCR: {rate:.0f}% | Events: {len(events)}")

                if max_frames and processed >= max_frames:
                    break

            frame_count += 1

    except KeyboardInterrupt:
        logger.info("Interrupted")
    finally:
        video.release()

    if start_time > 0 or end_time is not None:
        events = [
            e for e in events
            if e['timestamp'] >= float(start_time or 0.0) and (end_time is None or e['timestamp'] <= float(end_time))
        ]

    # Summary
    if end_time is not None or float(config.start_time or 0.0) > 0:
        min_t = float(config.start_time or 0.0)
        events = [
            e for e in events
            if e['timestamp'] >= min_t and (end_time is None or e['timestamp'] <= float(end_time))
        ]

    total = max(processed, 1)
    logger.info("-" * 60)
    logger.info(f"Analysis complete: {processed} frames")
    logger.info(f"   OCR Success: {stats['success']} ({stats['success']/total*100:.1f}%)")
    logger.info(f"   OCR Failures: {stats['fail']} ({stats['fail']/total*100:.1f}%)")
    logger.info(f"   Low Confidence: {stats['low_conf']} ({stats['low_conf']/total*100:.1f}%)")
    logger.info(f"   Events detected: {len(events)}")

    if stats['fail'] > processed * 0.5:
        logger.warning("High OCR failure rate. Run with --visualize to check ROI.")

    return events


def _iter_ffmpeg_sampled_frames(
    video_source: str,
    *,
    sample_interval: float,
    start_time: float = 0.0,
    max_frames: Optional[int] = None,
) -> Iterator[Tuple[int, float, np.ndarray]]:
    """Yield sampled frames by streaming from FFmpeg over image2pipe MJPEG.

    This avoids downloading the full source video to disk/RAM first.
    """
    if sample_interval <= 0:
        raise ValueError("sample_interval must be > 0")

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if start_time > 0:
        cmd.extend(["-ss", str(start_time)])
    cmd.extend(
        [
            "-i",
            video_source,
            "-vf",
            f"fps=1/{sample_interval}",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "3",
            "-",
        ]
    )

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1024 * 1024,
    )

    if proc.stdout is None:
        proc.kill()
        raise RuntimeError("FFmpeg pipe failed to initialize")

    buffer = bytearray()
    frame_index = 0
    soi = b"\xff\xd8"
    eoi = b"\xff\xd9"

    try:
        while True:
            chunk = proc.stdout.read(256 * 1024)
            if not chunk:
                break
            buffer.extend(chunk)

            while True:
                start = buffer.find(soi)
                if start < 0:
                    break
                end = buffer.find(eoi, start + 2)
                if end < 0:
                    break

                jpg = bytes(buffer[start : end + 2])
                del buffer[: end + 2]

                frame = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    continue

                timestamp = start_time + (frame_index * sample_interval)
                yield frame_index, timestamp, frame
                frame_index += 1

                if max_frames and frame_index >= max_frames:
                    proc.kill()
                    return

        proc.wait(timeout=30)
        if proc.returncode not in (0, None):
            stderr = (proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else "").strip()
            raise RuntimeError(f"FFmpeg stream failed: {stderr or 'unknown ffmpeg error'}")
    finally:
        if proc.poll() is None:
            proc.kill()


def process_video_streaming(
    video_source: str,
    config: ScoreboardConfig,
    sample_interval: float = 1.0,
    max_frames: Optional[int] = None,
    min_confidence: float = 0.4,
    cancel_event=None,
    progress_callback=None,
) -> List[Dict]:
    """Process a remote/local source by streaming sampled frames via FFmpeg.

    Intended for very large videos where full download to /tmp is not safe.
    """
    logger.info("=" * 60)
    logger.info("🏏 CRICKET HIGHLIGHT DETECTION (STREAMING)")
    logger.info("=" * 60)

    reader = OCRScoreReader(config, use_gpu=config.use_gpu)
    detector = EventDetector()
    events: List[Dict] = []

    stats = {"success": 0, "fail": 0, "low_conf": 0}
    last_valid_score: Optional[ScoreState] = None
    candidate_score: Optional[ScoreState] = None
    candidate_count = 0

    logger.info("Source: %s", video_source)
    logger.info("Sampling: every %.2fs", sample_interval)
    logger.info("Confidence threshold: %.2f", min_confidence)

    end_time = getattr(config, 'end_time', None)
    scan_end = (float(end_time) + 3.0) if end_time is not None else None

    processed = 0
    for _, timestamp, frame in _iter_ffmpeg_sampled_frames(
        video_source,
        sample_interval=sample_interval,
        start_time=float(config.start_time or 0.0),
        max_frames=max_frames,
    ):
        _raise_if_cancelled(cancel_event)
        if scan_end is not None and timestamp >= scan_end:
            logger.info(f"Reached end_time cutoff ({end_time}s), stopping stream")
            break

        processed += 1

        prev_wickets = detector.get_last_wickets()
        roi = reader.extract_score_roi(frame, None)
        raw_roi = reader.extract_raw_score_roi(frame)
        score, conf, _ = (None, 0.0, "<no ROI>") if roi is None else reader.read_score(
            roi,
            min_confidence,
            prev_wickets,
            raw_roi=raw_roi,
        )

        if score is None and 0 < conf < min_confidence:
            stats["low_conf"] += 1

        overs_roi = reader.extract_overs_roi(frame, None)
        overs = reader.read_overs(overs_roi) if overs_roi is not None else None

        if score is not None:
            stats["success"] += 1
        else:
            stats["fail"] += 1

        event, last_valid_score, candidate_score, candidate_count, _ = _step_score_confirmation(
            detector, score, True, timestamp, overs,
            last_valid_score, candidate_score, candidate_count,
        )
        if event:
            events.append(event)

        if progress_callback is not None and processed % 10 == 0:
            progress_callback(min(95, max(1, processed // 5)), processed)

        if processed % 100 == 0:
            success_rate = stats["success"] / max(processed, 1) * 100
            logger.info(
                "Progress: %s frames | OCR %.0f%% | Events %s",
                processed,
                success_rate,
                len(events),
            )

    if end_time is not None or float(config.start_time or 0.0) > 0:
        min_t = float(config.start_time or 0.0)
        events = [
            e for e in events
            if e['timestamp'] >= min_t and (end_time is None or e['timestamp'] <= float(end_time))
        ]

    total = max(processed, 1)
    logger.info("-" * 60)
    logger.info("Streaming analysis complete: %s frames", processed)
    logger.info("   OCR Success: %s (%.1f%%)", stats["success"], stats["success"] / total * 100)
    logger.info("   OCR Failures: %s (%.1f%%)", stats["fail"], stats["fail"] / total * 100)
    logger.info("   Low Confidence: %s (%.1f%%)", stats["low_conf"], stats["low_conf"] / total * 100)
    logger.info("   Events detected: %s", len(events))
    return events


# OUTPUT GENERATION
# Clip extraction padding (seconds) - captures bowler run-up + delivery + celebration with zero trailing junk
PADDING_BEFORE: float = 10.0
PADDING_AFTER: float = 5.0

# Smart merge threshold: merge clips only when closely spaced to avoid dragging idle dead-ball footage
MERGE_GAP_THRESHOLD: float = 4.0


def _has_audio_stream(video_path: str) -> bool:
    """Return True if the video source contains at least one audio stream."""
    cmd = [
        'ffprobe', '-v', 'error', '-select_streams', 'a:0',
        '-show_entries', 'stream=codec_type',
        '-of', 'default=noprint_wrappers=1:nokey=1', video_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return res.returncode == 0 and bool(res.stdout.strip())
    except (subprocess.SubprocessError, OSError):
        return False


def get_video_duration(video_path: str) -> float:
    """Get video duration in seconds using FFprobe."""
    cmd = [
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', video_path
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return float(result.stdout.strip())
    except (ValueError, subprocess.SubprocessError) as e:
        logger.warning(f"Could not determine video duration: {e}")
    return float('inf')  # Fallback: no upper bound


def calculate_clip_ranges(
    events: List[Dict],
    video_duration: float,
    padding_before: float = PADDING_BEFORE,
    padding_after: float = PADDING_AFTER,
    merge_gap: float = MERGE_GAP_THRESHOLD,
    min_time: float = 0.0,
    max_time: Optional[float] = None,
) -> List[Dict]:
    """
    Calculate merged clip ranges from event timestamps, bounded cleanly within [min_time, max_time].
    """
    if not events:
        return []

    lower_bound = max(0.0, float(min_time or 0.0))
    upper_bound = min(video_duration, float(max_time)) if max_time is not None else video_duration
    if upper_bound <= lower_bound:
        return []

    sorted_events = sorted(events, key=lambda e: e['timestamp'])

    # Step 1: Create raw time ranges with padding (strictly bounded to trim window & duration)
    raw_ranges = []
    for event in sorted_events:
        ts = event['timestamp']
        start = max(lower_bound, ts - padding_before)
        end = min(upper_bound, ts + padding_after)
        if end - start < 0.5:
            continue
        raw_ranges.append({
            'start': start,
            'end': end,
            'events': [event]
        })

    if not raw_ranges:
        return []

    # Step 2: Sort by start time
    raw_ranges.sort(key=lambda r: r['start'])
    
    # Step 3: Smart merge - coalesce overlapping/nearby clips
    merged = [raw_ranges[0]]
    
    for current in raw_ranges[1:]:
        last = merged[-1]
        
        if current['start'] <= last['end'] + merge_gap:
            last['end'] = max(last['end'], current['end'])
            last['events'].extend(current['events'])
            logger.debug(f"Merged clips: {last['start']:.1f}s - {last['end']:.1f}s "
                        f"({len(last['events'])} events)")
        else:
            merged.append(current)
    
    logger.info(f"Clip coalescing: {len(events)} events → {len(merged)} clips")
    for i, clip in enumerate(merged, 1):
        duration = clip['end'] - clip['start']
        event_types = [e['type'] for e in clip['events']]
        logger.info(f"   Clip {i}: {clip['start']:.1f}s - {clip['end']:.1f}s "
                   f"({duration:.1f}s, events: {event_types})")
    
    return merged


def _extract_clip_segment(
    video_path: str,
    start: float,
    duration: float,
    output_path: str,
    has_audio: Optional[bool] = None,
) -> Tuple[bool, str]:
    """
    Cut a single clip with frame-accurate seeking, clean zero-based PTS timestamps,
    and uniform audio/video streams ready for smooth xfade supercut stitching.
    """
    if duration <= 0.2:
        return False, "Clip duration too short"

    audio_present = _has_audio_stream(video_path) if has_audio is None else has_audio
    encode_cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-ss', f"{start:.3f}",
        '-i', video_path,
        '-t', f"{duration:.3f}",
        '-map', '0:v:0',
        '-map', '0:a?',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22',
        '-g', '30',
        '-pix_fmt', 'yuv420p',
    ]
    if audio_present:
        encode_cmd.extend(['-c:a', 'aac', '-b:a', '128k', '-ar', '44100', '-ac', '2'])
    else:
        encode_cmd.append('-an')
    encode_cmd.extend([
        '-avoid_negative_ts', 'make_zero',
        '-fflags', '+genpts',
        '-movflags', '+faststart',
        '-y', str(output_path),
    ])

    result = subprocess.run(encode_cmd, capture_output=True)
    if result.returncode == 0:
        return True, ""

    copy_cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-ss', f"{start:.3f}",
        '-i', video_path,
        '-t', f"{duration:.3f}",
        '-c', 'copy',
        '-avoid_negative_ts', 'make_zero',
        '-y', str(output_path),
    ]
    fallback = subprocess.run(copy_cmd, capture_output=True)
    if fallback.returncode == 0:
        return True, ""
    return False, fallback.stderr.decode(errors='ignore')[:200]


def extract_single_clip_worker(args: Tuple) -> Optional[str]:
    """
    Worker function to extract a single clip in parallel.
    """
    video_path, start, duration, output_path, clip_name = args[:5]
    has_audio = args[5] if len(args) > 5 else None
    ok, err = _extract_clip_segment(video_path, start, duration, output_path, has_audio=has_audio)
    if ok:
        size = Path(output_path).stat().st_size / (1024 * 1024)
        logger.debug(f"{clip_name} ({duration:.1f}s, {size:.1f} MB)")
        return str(output_path)
    logger.error(f"{clip_name} failed: {err}")
    return None


def extract_clips_parallel(
    video_path: str,
    events: List[Dict],
    output_dir: str,
    before: float = PADDING_BEFORE,
    after: float = PADDING_AFTER,
    merge_gap: float = MERGE_GAP_THRESHOLD,
    max_workers: int = 4,
    cancel_event=None,
    executor_callback=None,
    min_time: float = 0.0,
    max_time: Optional[float] = None,
) -> List[str]:
    """
    OPTIMIZED: Extract clips in parallel using ProcessPoolExecutor.
    """
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    
    if not events:
        logger.warning("No events to extract clips from")
        return []
    
    logger.info(f"PARALLEL Clip Extraction ({max_workers} workers)")
    start_time = time.time()
    
    video_duration = get_video_duration(video_path)
    has_audio = _has_audio_stream(video_path)
    clip_ranges = calculate_clip_ranges(
        events, video_duration, before, after, merge_gap,
        min_time=min_time, max_time=max_time,
    )
    
    logger.info(f"Extracting {len(clip_ranges)} clips (padding: {before}s before, {after}s after)")
    
    tasks = []
    for i, clip_range in enumerate(clip_ranges):
        start = clip_range['start']
        duration = clip_range['end'] - start
        
        event_types = '_'.join(sorted(set(e['type'] for e in clip_range['events'])))
        player_names = [e.get('batsman', 'Unknown') for e in clip_range['events']]
        known_names = [n for n in player_names if n != 'Unknown']
        primary_player = known_names[0] if known_names else 'Unknown'
        safe_player = re.sub(r'[^A-Za-z0-9]', '', primary_player)
        
        clip_name = f"{safe_player}_{event_types}_{int(start)}s.mp4"
        clip_path = Path(output_dir) / clip_name
        
        tasks.append((video_path, start, duration, str(clip_path), clip_name, has_audio))
    
    _raise_if_cancelled(cancel_event)
    clips = []
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        if executor_callback is not None:
            executor_callback(executor)
        futures = [executor.submit(extract_single_clip_worker, task) for task in tasks]

        for future in futures:
            _raise_if_cancelled(cancel_event)
            result = future.result()
            if result:
                clips.append(result)
    
    elapsed = time.time() - start_time
    logger.info(f"Extracted {len(clips)} clips in {elapsed:.1f}s ({len(clips)/max(elapsed, 0.01):.1f} clips/s)")
    
    return clips


def extract_clips(
    video_path: str,
    events: List[Dict],
    output_dir: str,
    before: float = PADDING_BEFORE,
    after: float = PADDING_AFTER,
    merge_gap: float = MERGE_GAP_THRESHOLD,
    cancel_event=None,
    min_time: float = 0.0,
    max_time: Optional[float] = None,
) -> List[str]:
    """
    Extract video clips around detected events using FFmpeg with smart merging.
    """
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    clips = []
    
    if not events:
        logger.warning("No events to extract clips from")
        return clips
    
    video_duration = get_video_duration(video_path)
    has_audio = _has_audio_stream(video_path)
    logger.info(f"Video duration: {video_duration:.1f}s")
    
    clip_ranges = calculate_clip_ranges(
        events, video_duration, before, after, merge_gap,
        min_time=min_time, max_time=max_time,
    )
    
    logger.info(f"\nExtracting {len(clip_ranges)} clips "
               f"(padding: {before}s before, {after}s after, merge gap: {merge_gap}s)")
    
    for i, clip_range in enumerate(clip_ranges, 1):
        _raise_if_cancelled(cancel_event)
        start = clip_range['start']
        end = clip_range['end']
        duration = end - start
        event_count = len(clip_range['events'])
        
        event_types = '_'.join(sorted(set(e['type'] for e in clip_range['events'])))
        player_names = [e.get('batsman', 'Unknown') for e in clip_range['events']]
        known_names = [n for n in player_names if n != 'Unknown']
        primary_player = known_names[0] if known_names else 'Unknown'
        safe_player = re.sub(r'[^A-Za-z0-9]', '', primary_player)
        clip_name = f"{safe_player}_{event_types}_{int(start)}s.mp4"
        clip_path = Path(output_dir) / clip_name
        
        ok, err = _extract_clip_segment(video_path, start, duration, str(clip_path), has_audio=has_audio)
        if ok:
            clips.append(str(clip_path))
            size = clip_path.stat().st_size / (1024 * 1024)
            logger.info(f"  [{i}/{len(clip_ranges)}] {clip_name} "
                       f"({duration:.1f}s, {event_count} events, {size:.1f} MB)")
        else:
            logger.error(f"  [{i}/{len(clip_ranges)}] Failed: {clip_name} ({err})")
    
    return clips


def create_supercut(
    clips: List[str],
    output_path: str,
    transition_duration: float = 0.9,
) -> Optional[str]:
    """
    Assemble highlight clips into a smooth supercut using broadcast-style
    direct cross-dissolve video/audio crossfades (xfade=fade + acrossfade,
    no black screen between clips), batching automatically when >25 clips,
    and falling back to faststream concat if xfade fails.
    """
    if not clips:
        return None

    if len(clips) > 25:
        chunk_size = 15
        temp_chunks: List[str] = []
        out_p = Path(output_path)
        try:
            for idx in range(0, len(clips), chunk_size):
                batch = clips[idx:idx + chunk_size]
                chunk_path = str(out_p.with_name(f"{out_p.stem}_chunk_{idx // chunk_size}.mp4"))
                res = create_supercut(batch, chunk_path, transition_duration=transition_duration)
                if not res:
                    raise RuntimeError(f"Chunk {idx // chunk_size} failed")
                temp_chunks.append(res)
            return create_supercut(temp_chunks, output_path, transition_duration=transition_duration)
        finally:
            for tc in temp_chunks:
                Path(tc).unlink(missing_ok=True)

    if len(clips) >= 2:
        durations = [get_video_duration(c) for c in clips]
        if all(d != float('inf') and d >= 1.5 for d in durations):
            d = min(float(transition_duration), min(durations) * 0.35)
            all_have_audio = all(_has_audio_stream(c) for c in clips)

            filter_parts: List[str] = []
            for idx in range(len(clips)):
                filter_parts.append(f"[{idx}:v]settb=AVTB,setpts=PTS-STARTPTS[v{idx}]")
                if all_have_audio:
                    filter_parts.append(f"[{idx}:a]asetpts=PTS-STARTPTS[a{idx}]")

            cur_v = "v0"
            cur_a = "a0"
            cumulative = durations[0]
            for idx in range(1, len(clips)):
                offset = max(0.0, cumulative - d)
                next_v = f"vx{idx}"
                filter_parts.append(
                    f"[{cur_v}][v{idx}]xfade=transition=fade:duration={d:.3f}:offset={offset:.3f}[{next_v}]"
                )
                cur_v = next_v

                if all_have_audio:
                    next_a = f"ax{idx}"
                    filter_parts.append(
                        f"[{cur_a}][a{idx}]acrossfade=d={d:.3f}:c1=tri:c2=tri[{next_a}]"
                    )
                    cur_a = next_a

                cumulative += durations[idx] - d

            # Subtle opening/closing fade on the full reel
            reel_out_st = max(0.0, cumulative - 0.5)
            filter_parts.append(
                f"[{cur_v}]fade=t=in:st=0:d=0.400,fade=t=out:st={reel_out_st:.3f}:d=0.500[vout]"
            )
            if all_have_audio:
                filter_parts.append(
                    f"[{cur_a}]afade=t=in:st=0:d=0.350,afade=t=out:st={reel_out_st:.3f}:d=0.450[aout]"
                )

            cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error']
            for clip in clips:
                cmd.extend(['-i', str(Path(clip).absolute())])
            cmd.extend(['-filter_complex', ';'.join(filter_parts), '-map', '[vout]'])
            if all_have_audio:
                cmd.extend(['-map', '[aout]', '-c:a', 'aac', '-b:a', '128k', '-ar', '44100', '-ac', '2'])
            else:
                cmd.append('-an')
            cmd.extend([
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22',
                '-pix_fmt', 'yuv420p',
                '-movflags', '+faststart',
                '-y', str(output_path),
            ])
            xfade_res = subprocess.run(cmd, capture_output=True)
            if xfade_res.returncode == 0 and Path(output_path).exists():
                size = Path(output_path).stat().st_size / (1024 * 1024)
                logger.info(f"🎬 Supercut created with {d:.2f}s cross-dissolve xfade: {output_path} ({size:.1f} MB)")
                return output_path
            logger.warning(
                "xfade supercut failed (%s); falling back to concat",
                xfade_res.stderr.decode(errors='ignore')[:200],
            )

    concat_file = Path(output_path).with_suffix('.txt')
    with open(concat_file, 'w') as f:
        for clip in clips:
            f.write(f"file '{Path(clip).absolute()}'\n")

    cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-f', 'concat', '-safe', '0', '-i', str(concat_file),
        '-c', 'copy', '-fflags', '+genpts', '-movflags', '+faststart',
        '-y', str(output_path),
    ]
    result = subprocess.run(cmd, capture_output=True)
    concat_file.unlink(missing_ok=True)

    if result.returncode == 0:
        size = Path(output_path).stat().st_size / (1024 * 1024)
        logger.info(f"🎬 Supercut created: {output_path} ({size:.1f} MB)")
        return output_path

    logger.error("Failed to create supercut")
    return None


def extract_player_innings_highlights(
    video_path: str,
    events: List[Dict],
    output_dir: str,
    before: float = PADDING_BEFORE,
    after: float = PADDING_AFTER,
    merge_gap: float = MERGE_GAP_THRESHOLD
) -> Dict[str, str]:
    """
    Generate individual highlight reels for each player (Player_Innings.mp4).
    
    Groups events by batsman and creates a separate supercut for each player,
    enabling player-specific highlight reels like "KOHLI_Innings.mp4".
    
    Args:
        video_path: Path to source video
        events: List of detected events with 'batsman' and 'timestamp' keys
        output_dir: Directory for output reels
        before: Seconds of padding before each event
        after: Seconds of padding after each event
        merge_gap: Merge clips if gap between them is <= this value
    
    Returns:
        Dict mapping player name to reel path (e.g., {'KOHLI': 'path/KOHLI_Innings.mp4'})
    """
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    video_id = Path(video_path).stem
    
    # Group events by player
    player_events: Dict[str, List[Dict]] = {}
    for event in events:
        player = event.get('batsman', 'Unknown')
        if player == 'Unknown':
            continue
        if player not in player_events:
            player_events[player] = []
        player_events[player].append(event)
    
    if not player_events:
        logger.warning("No player-attributed events to create innings highlights")
        return {}
    
    logger.info(f"\n🏏 Generating innings highlights for {len(player_events)} players:")
    for player, evts in player_events.items():
        fours = len([e for e in evts if e['type'] == 'FOUR'])
        sixes = len([e for e in evts if e['type'] == 'SIX'])
        logger.info(f"   {player}: {len(evts)} events ({fours} fours, {sixes} sixes)")
    
    video_duration = get_video_duration(video_path)
    player_reels: Dict[str, str] = {}
    
    for player, evts in player_events.items():
        # Calculate clip ranges for this player's events
        clip_ranges = calculate_clip_ranges(evts, video_duration, before, after, merge_gap)
        
        if not clip_ranges:
            continue
        
        # Temporary clips directory for this player
        temp_dir = Path(output_dir) / f".temp_{player}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        
        clips = []
        for i, clip_range in enumerate(clip_ranges, 1):
            start = clip_range['start']
            duration = clip_range['end'] - start
            
            clip_path = temp_dir / f"clip_{i:03d}.mp4"
            cmd = [
                'ffmpeg', '-ss', str(start), '-i', video_path,
                '-t', str(duration), '-c', 'copy',
                '-avoid_negative_ts', '1', '-y', str(clip_path)
            ]
            
            result = subprocess.run(cmd, capture_output=True)
            if result.returncode == 0:
                clips.append(str(clip_path))
        
        if not clips:
            continue
        
        # Create player innings supercut
        safe_name = re.sub(r'[^A-Za-z0-9]', '', player)
        reel_path = str(Path(output_dir) / f"{video_id}_{safe_name}_Innings.mp4")
        
        # Concatenate clips
        concat_file = temp_dir / "concat.txt"
        with open(concat_file, 'w') as f:
            for clip in clips:
                f.write(f"file '{Path(clip).absolute()}'\n")
        
        cmd = ['ffmpeg', '-f', 'concat', '-safe', '0', '-i', str(concat_file),
               '-c', 'copy', '-y', reel_path]
        result = subprocess.run(cmd, capture_output=True)
        
        # Cleanup temp files
        for clip in clips:
            Path(clip).unlink(missing_ok=True)
        concat_file.unlink(missing_ok=True)
        temp_dir.rmdir()
        
        if result.returncode == 0:
            size = Path(reel_path).stat().st_size / (1024 * 1024)
            duration = sum(r['end'] - r['start'] for r in clip_ranges)
            logger.info(f"   {safe_name}_Innings.mp4 ({duration:.1f}s, {size:.1f} MB)")
            player_reels[player] = reel_path
        else:
            logger.error(f"   Failed to create {player} innings highlight")
    
    return player_reels


def save_events_csv(events: List[Dict], output_path: str):
    """Save events to CSV file with player attribution."""
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['timestamp', 'type', 'batsman', 'description'])
        for event in events:
            writer.writerow([
                event['timestamp'],
                event['type'],
                event.get('batsman', 'Unknown'),
                event['description']
            ])
    logger.info(f"📄 Events saved: {output_path}")


# CLI
def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description='Cricket Highlight Generator - OCR-based')

    parser.add_argument('--video-path', required=True, help='Path to video file')
    parser.add_argument('--config', help='Path to config JSON file')
    parser.add_argument('--output-dir', default='storage/trimmed', help='Clips output directory')
    parser.add_argument('--supercut-dir', default='storage/highlight', help='Supercut output directory')
    parser.add_argument('--csv-output', help='Save events to CSV')

    parser.add_argument('--interval', type=float, default=1.0, help='Sample interval (seconds)')
    parser.add_argument('--max-frames', type=int, help='Max frames to process')
    parser.add_argument('--start-time', type=float, default=0.0, help='Start time (seconds, default: 0)')
    parser.add_argument('--min-confidence', type=float, default=0.4, help='OCR confidence threshold')

    # ROI overrides
    parser.add_argument('--roi-x', type=int)
    parser.add_argument('--roi-y', type=int)
    parser.add_argument('--roi-width', type=int)
    parser.add_argument('--roi-height', type=int)
    parser.add_argument('--overs-roi-x', type=int)
    parser.add_argument('--overs-roi-y', type=int)
    parser.add_argument('--overs-roi-width', type=int)
    parser.add_argument('--overs-roi-height', type=int)
    # Batsman name ROI (for player attribution)
    parser.add_argument('--batsman-roi-x', type=int, help='X coordinate of batsman name region')
    parser.add_argument('--batsman-roi-y', type=int, help='Y coordinate of batsman name region')
    parser.add_argument('--batsman-roi-width', type=int, help='Width of batsman name region')
    parser.add_argument('--batsman-roi-height', type=int, help='Height of batsman name region')
    # Bowler name ROI (for bowler spell tracking)
    parser.add_argument('--bowler-roi-x', type=int, help='X coordinate of bowler name region')
    parser.add_argument('--bowler-roi-y', type=int, help='Y coordinate of bowler name region')
    parser.add_argument('--bowler-roi-width', type=int, help='Width of bowler name region')
    parser.add_argument('--bowler-roi-height', type=int, help='Height of bowler name region')

    parser.add_argument('--before', type=float, default=PADDING_BEFORE, help=f'Seconds before event (default: {PADDING_BEFORE})')
    parser.add_argument('--after', type=float, default=PADDING_AFTER, help=f'Seconds after event (default: {PADDING_AFTER})')
    parser.add_argument('--merge-gap', type=float, default=MERGE_GAP_THRESHOLD, help=f'Merge clips if gap <= this (default: {MERGE_GAP_THRESHOLD}s)')
    parser.add_argument('--no-clips', action='store_true', help='Skip clip extraction')
    parser.add_argument('--no-supercut', action='store_true', help='Skip supercut')
    parser.add_argument('--player-innings', action='store_true', 
                        help='Generate individual innings highlights for each player (e.g., KOHLI_Innings.mp4)')
    parser.add_argument('--player-reels-dir', default='storage/player_reels',
                        help='Output directory for player innings reels')

    parser.add_argument('--visualize', action='store_true', help='Visualize ROI and exit')
    parser.add_argument('--timestamp', type=float, default=0.0, help='Timestamp for visualization')
    parser.add_argument('--debug-mode', action='store_true', help='Save debug frames')
    parser.add_argument('--verbose', action='store_true', help='Verbose logging')
    parser.add_argument('--gpu', action='store_true', help='Enable GPU acceleration')
    
    # Auto-calibration
    parser.add_argument('--auto-calibrate', action='store_true', 
                        help='Automatically detect scoreboard ROI (recommended for new videos)')
    parser.add_argument('--save-config', type=str, 
                        help='Save auto-calibrated config to JSON file')

    return parser.parse_args()


def apply_roi_overrides(config: ScoreboardConfig, args):
    """Apply CLI ROI overrides to config."""
    if args.roi_x is not None:
        config.roi_x = args.roi_x
    if args.roi_y is not None:
        config.roi_y = args.roi_y
    if args.roi_width is not None:
        config.roi_width = args.roi_width
    if args.roi_height is not None:
        config.roi_height = args.roi_height
    if args.overs_roi_x is not None:
        config.overs_roi_x = args.overs_roi_x
    if args.overs_roi_y is not None:
        config.overs_roi_y = args.overs_roi_y
    if args.overs_roi_width is not None:
        config.overs_roi_width = args.overs_roi_width
    if args.overs_roi_height is not None:
        config.overs_roi_height = args.overs_roi_height
    # Batsman name ROI
    if args.batsman_roi_x is not None:
        config.batsman_roi_x = args.batsman_roi_x
    if args.batsman_roi_y is not None:
        config.batsman_roi_y = args.batsman_roi_y
    if args.batsman_roi_width is not None:
        config.batsman_roi_width = args.batsman_roi_width
    if args.batsman_roi_height is not None:
        config.batsman_roi_height = args.batsman_roi_height
    # Bowler name ROI
    if hasattr(args, 'bowler_roi_x') and args.bowler_roi_x is not None:
        config.bowler_roi_x = args.bowler_roi_x
    if hasattr(args, 'bowler_roi_y') and args.bowler_roi_y is not None:
        config.bowler_roi_y = args.bowler_roi_y
    if hasattr(args, 'bowler_roi_width') and args.bowler_roi_width is not None:
        config.bowler_roi_width = args.bowler_roi_width
    if hasattr(args, 'bowler_roi_height') and args.bowler_roi_height is not None:
        config.bowler_roi_height = args.bowler_roi_height


def main():
    args = parse_args()

    if args.verbose:
        logger.setLevel(logging.DEBUG)
        logging.getLogger().setLevel(logging.DEBUG)

    logger.info(f"GPU: {'ENABLED' if args.gpu else 'DISABLED'}")

    config = ScoreboardConfig(args.config)
    config.use_gpu = args.gpu
    config.start_time = args.start_time
    
    # Auto-calibration mode
    if args.auto_calibrate:
        calibration = auto_calibrate_roi(args.video_path, use_gpu=args.gpu)
        
        if calibration:
            # Apply calibrated ROI to config
            config.roi_x = calibration['score']['x']
            config.roi_y = calibration['score']['y']
            config.roi_width = calibration['score']['width']
            config.roi_height = calibration['score']['height']
            
            config.overs_roi_x = calibration['overs']['x']
            config.overs_roi_y = calibration['overs']['y']
            config.overs_roi_width = calibration['overs']['width']
            config.overs_roi_height = calibration['overs']['height']
            
            config.batsman_roi_x = calibration['batsman_name']['x']
            config.batsman_roi_y = calibration['batsman_name']['y']
            config.batsman_roi_width = calibration['batsman_name']['width']
            config.batsman_roi_height = calibration['batsman_name']['height']
            
            # Apply suggested start time if detected
            suggested_start = calibration.get('suggested_start_time')
            if suggested_start is not None and args.start_time == 0:
                config.start_time = suggested_start
                logger.info(f"📍 Auto-applying start time: {suggested_start}s")
            
            # Save config if requested
            if args.save_config:
                config.save(args.save_config, suggested_start_time=suggested_start)
                logger.info(f"📁 Config saved to: {args.save_config}")
            
            # Show visualization at suggested start time (not 60s)
            viz_timestamp = args.timestamp if args.timestamp else (suggested_start if suggested_start else 60.0)
            logger.info("\n🔍 Generating ROI visualization...")
            visualize_roi(args.video_path, config, viz_timestamp)
            logger.info("   Check 'roi_check.jpg' to verify detection accuracy")
        else:
            logger.error("Auto-calibration failed. Please use manual ROI settings.")
            return
    
    # Apply manual CLI overrides (these take precedence over auto-calibration)
    apply_roi_overrides(config, args)

    if args.visualize:
        visualize_roi(args.video_path, config, args.timestamp)
        return

    events = process_video(
        args.video_path, config,
        sample_interval=args.interval,
        max_frames=args.max_frames,
        debug_mode=args.debug_mode,
        min_confidence=args.min_confidence
    )

    if start_time > 0 or end_time is not None:
        events = [
            e for e in events
            if e['timestamp'] >= float(start_time or 0.0) and (end_time is None or e['timestamp'] <= float(end_time))
        ]

    # Summary
    counts = {}
    for e in events:
        counts[e['type']] = counts.get(e['type'], 0) + 1

    logger.info("\nEVENT SUMMARY")
    for t, c in sorted(counts.items()):
        logger.info(f"   {t}: {c}")

    if args.csv_output:
        save_events_csv(events, args.csv_output)

    if not events:
        logger.warning("No events detected")
        return

    video_id = Path(args.video_path).stem

    clips = []
    if not args.no_clips:
        clips = extract_clips(
            args.video_path, events, args.output_dir,
            before=args.before, after=args.after, merge_gap=args.merge_gap
        )

    if not args.no_supercut and clips:
        supercut_path = Path(args.supercut_dir) / f"{video_id}_highlights.mp4"
        supercut_path.parent.mkdir(parents=True, exist_ok=True)
        create_supercut(clips, str(supercut_path))

    # Generate player-specific innings highlights
    if args.player_innings:
        player_reels = extract_player_innings_highlights(
            args.video_path, events, args.player_reels_dir,
            before=args.before, after=args.after, merge_gap=args.merge_gap
        )
        if player_reels:
            logger.info(f"\n🏆 Generated {len(player_reels)} player innings reels:")
            for player, path in player_reels.items():
                logger.info(f"   {player}: {path}")

    logger.info("\nCOMPLETE")


if __name__ == '__main__':
    main()
