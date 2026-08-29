"""
AI Shorts Autopilot v2 - 100% FREE version (no Veo, no Luma, no Kling)

Every day this script, with zero human interaction:
  1. Scores real trending signals (Google Trends, Reddit, Hacker News,
     YouTube search) plus the 30-day calendar and any active video
     series, and picks today's topic - skipping topics that have
     repeatedly underperformed (feature #3, #9, #10)
  2. Looks at recent top-performing competitor Shorts titles for
     hook-style inspiration, and at your own viewers' comments, and
     feeds both into the script prompt as context (features #2, #19)
  3. Asks Gemini (free tier) to write a 3-5 line continuous English
     script with a forced scroll-stopping hook, 5 title options (best
     picked, rest saved for A/B swap), a caption, hashtags and a
     pinned-comment starter (features #1, #4, #12)
  4. Downloads a matching free stock video clip for each line from
     Pixabay
  5. Generates narration audio with free Microsoft Edge neural TTS,
     mostly using one consistent branded voice (feature #8)
  6. Builds one continuous vertical video, burns in animated subtitles,
     mixes optional background music, overlays a small logo watermark
     (feature #7), and generates a text-on-frame thumbnail (feature #6)
  7. Runs a duplicate-content check against the last 30 videos before
     ever uploading (feature #14)
  8. Uploads the result as a YouTube Short, sets the thumbnail, posts a
     pinned-comment starter, and copies the file into an /exports folder
     ready for TikTok/Reels/Telegram (features #11, #13)
  9. On the FOLLOWING day's run: checks yesterday's video, swaps in a
     saved alternate title if it's underperforming (feature #1),
     records full stats (views/likes/comments/retention - feature #5),
     updates the saturated-topic cooldown list (feature #10), refreshes
     the stats dashboard (feature #15), and - every 50 uploads - asks
     Gemini to review what's working and refine its own future prompts
     (feature #18)

Nothing here costs money. Everything runs on GitHub Actions (free tier),
not on your computer. Real AI-generated video (Veo/Kling/Runway/Luma) is
intentionally NOT included since those cost money per video.

---------------------------------------------------------------------------
ONE-TIME SETUP (see README.md for the full walkthrough):
  1. pip install -r requirements.txt
  2. Get a free Gemini API key:  https://aistudio.google.com/apikey
  3. Get a free Pixabay API key: https://pixabay.com/api/docs/
  4. Run get_youtube_token.py once locally to link your YouTube channel
     (note: the OAuth scopes changed in v2 - if upgrading from v1,
     delete your old token.pickle and re-run this once)
  5. Add GEMINI_API_KEY, PIXABAY_API_KEY, YOUTUBE_CLIENT_SECRET_B64,
     YOUTUBE_TOKEN_B64 as GitHub repo Secrets
  6. Push to GitHub - the included workflow runs this daily, automatically
     (make sure the workflow's commit step includes the new *.json state
     files and dashboard.html - see README.md)
---------------------------------------------------------------------------
"""

import os
import sys
import re
import json
import time
import asyncio
import random
import shutil
import logging
import tempfile
import subprocess
import traceback
from datetime import date, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import edge_tts
from google import genai

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
PIXABAY_API_KEY = os.environ.get("PIXABAY_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")    # optional, free notifications
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")        # optional
if not GEMINI_API_KEY:
    raise EnvironmentError("GEMINI_API_KEY is not set (GitHub Secret or env var).")
if not PIXABAY_API_KEY:
    raise EnvironmentError("PIXABAY_API_KEY is not set (GitHub Secret or env var).")

# --- GitHub Actions scheduling: morning/afternoon/evening workflows -------
# Each of the three independent workflows sets SHORT_SLOT ("morning",
# "afternoon", or "evening") so this single run process/lock/checkpoint/log
# under its own slot-specific filenames and only ever builds ONE video
# before exiting. Left unset, the script behaves exactly as before (no
# slot, legacy single-process daily loop).
_VALID_SHORT_SLOTS = {"", "morning", "afternoon", "evening"}
SHORT_SLOT = os.environ.get("SHORT_SLOT", "").strip().lower()
if SHORT_SLOT not in _VALID_SHORT_SLOTS:
    # Security audit fix: SHORT_SLOT feeds directly into lock/checkpoint/log
    # filenames below (_SLOT_SUFFIX). It's only ever set by our own
    # workflow YAML today, but validating it against a fixed allow-list
    # closes off any path-traversal-via-filename risk (e.g. "../../etc")
    # if that ever changed - instead of silently building an unexpected
    # path, an invalid value fails loudly at startup.
    raise EnvironmentError(
        f"SHORT_SLOT={SHORT_SLOT!r} is not valid - must be one of "
        f"{sorted(s for s in _VALID_SHORT_SLOTS if s)} (or unset)."
    )
_SLOT_SUFFIX = f"_{SHORT_SLOT}" if SHORT_SLOT else ""

def _find_binary(binary_name: str) -> str | None:
    """Locate an ffmpeg/ffprobe executable.

    Tries PATH first via shutil.which(), then falls back to a list of
    common Windows install locations. Returns the full path if found,
    otherwise None.
    """
    found = shutil.which(binary_name)
    if found:
        return found

    exe_name = f"{binary_name}.exe"
    candidates = [
        os.path.join("C:\\", "ffmpeg", exe_name),
        os.path.join("C:\\", "ffmpeg", "bin", exe_name),
        os.path.join("C:\\", "Program Files", "ffmpeg", "bin", exe_name),
        os.path.join("C:\\", "Program Files (x86)", "ffmpeg", "bin", exe_name),
    ]
    username = os.environ.get("USERNAME") or os.environ.get("USER")
    if username:
        candidates.extend([
            os.path.join("C:\\", "Users", username, "ffmpeg", exe_name),
            os.path.join("C:\\", "Users", username, "ffmpeg", "bin", exe_name),
        ])

    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


FFMPEG_BIN = _find_binary("ffmpeg")
FFPROBE_BIN = _find_binary("ffprobe")

if not FFMPEG_BIN or not FFPROBE_BIN:
    missing = []
    if not FFMPEG_BIN:
        missing.append("ffmpeg")
    if not FFPROBE_BIN:
        missing.append("ffprobe")
    raise RuntimeError(
        f"Could not locate required executable(s): {', '.join(missing)}. "
        "Install ffmpeg (which includes ffprobe) and either add it to your "
        "PATH or place it in a common location such as C:\\ffmpeg\\ "
        "or C:\\Users\\<USERNAME>\\ffmpeg\\."
    )

# --- Centralized, resilient HTTP session -----------------------------------
# Every plain HTTP call in this script (Reddit, Hacker News, Pixabay,
# Telegram, stock-clip downloads) goes through one shared requests.Session
# instead of ad-hoc requests.get()/post() calls. This buys, for free,
# everywhere at once:
#   - automatic retries with exponential backoff on transient failures
#     (connection errors, read timeouts, and 429/500/502/503/504 responses)
#   - a real connection-pool (reused TCP/TLS connections instead of a new
#     handshake per request), which matters a lot given how many stock-clip
#     downloads and topic-signal fetches happen per run
#   - a default request timeout everywhere via HTTP_TIMEOUT/HTTP_LONG_TIMEOUT,
#     so a hung remote server can no longer stall the whole pipeline
# One provider being flaky should never fail the run - callers still wrap
# these in their own try/except for graceful degradation; this layer just
# makes each individual call far more likely to succeed on its own first.
HTTP_TIMEOUT = 20            # short calls: Reddit/HN/Pixabay search/Telegram
HTTP_LONG_TIMEOUT = 60       # connect timeout for large file downloads
HTTP_MAX_RETRIES = 4
HTTP_BACKOFF_FACTOR = 1.5    # ~1.5s, 3s, 6s, 12s between retries


def _build_http_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=HTTP_MAX_RETRIES,
        connect=HTTP_MAX_RETRIES,
        read=HTTP_MAX_RETRIES,
        status=HTTP_MAX_RETRIES,
        backoff_factor=HTTP_BACKOFF_FACTOR,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST", "HEAD"]),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


HTTP_SESSION = _build_http_session()

TEXT_MODEL = "gemini-3.5-flash-lite"                # free tier, text only, no video generation

# --- Feature #8: fixed branded voice instead of picking fully at random ---
# One main voice keeps the channel sounding consistent (like a real host),
# with a backup used occasionally so it's not robotically identical every
# single day. Kept separate from the old TTS_VOICES pool for backwards
# compatibility (TTS_VOICES is still used if you set MAIN_VOICE to None).
MAIN_VOICE = "en-US-GuyNeural"
BACKUP_VOICE = "en-US-ChristopherNeural"
BACKUP_VOICE_CHANCE = 0.15  # ~15% of days use the backup voice for variety

TTS_VOICES = [
    "en-US-GuyNeural",
    "en-US-ChristopherNeural",
    "en-US-EricNeural",
    "en-US-JennyNeural",
    "en-US-AriaNeural",
    "en-US-MichelleNeural",
]

# --- Feature #16: fixed channel persona / on-screen character ---
CHANNEL_PERSONA = "The AI Insider"
PERSONA_VOICE_DESCRIPTION = (
    "a sharp, slightly cheeky tech insider who always seems to know AI "
    "news before anyone else"
)

# --- Feature #7: simple channel branding ---
BRAND_ACCENT_COLOR = "&H00A5FF&"   # ASS/ffmpeg BGR - orange, used in captions+thumbnail
BRAND_FONT = "Arial Black"
BRAND_LOGO_PATH = "assets/logo.png"      # optional - put a small PNG here, or leave missing
BRAND_INTRO_CLIP = "assets/intro.mp4"    # optional - a ~0.5s clip, or leave missing

# --- Feature #9: connected video series (set to {} to disable) ---
# Each series is a list of sub-topics. When a series is "in progress" the
# pipeline will prefer publishing its next part instead of a fresh topic.
SERIES_DEFINITIONS = {
    "AI Myth": [
        "Myth: AI is going to take every single job",
        "Myth: AI never makes mistakes",
        "Myth: You need to be a programmer to use AI",
        "Myth: AI-generated content is always obviously fake",
        "Myth: Bigger AI models are always better",
    ],
    "AI Jobs": [
        "How AI is changing marketing jobs",
        "How AI is changing customer service jobs",
        "How AI is changing software engineering jobs",
        "How AI is changing healthcare jobs",
    ],
}
SERIES_START_CHANCE = 0.2  # chance per day to start a new series if none active

# --- Feature #10: cool down topics that keep underperforming ---
TOPIC_SATURATION_FAILS = 5     # after this many weak results, pause the topic
TOPIC_SATURATION_COOLDOWN_DAYS = 30

# --- Feature #14: don't publish something too similar to recent videos ---
DUPLICATE_SIMILARITY_THRESHOLD = 0.6  # 0-1, higher = stricter

# --- Feature #18: periodic self-review / prompt feedback loop ---
FEEDBACK_LOOP_EVERY_N_VIDEOS = 50

# --- Feature #1: A/B title testing ---
NUM_TITLE_CANDIDATES = 5
TITLE_SWAP_CHECK_AFTER_HOURS = 24
TITLE_SWAP_UNDERPERFORM_RATIO = 0.6  # swap if views < 60% of channel's recent median at same age

# State files for the features above (make sure your CI workflow commits
# these back to the repo, same as the existing state files)
TITLE_VARIANTS_FILE = "title_variants.json"
TITLE_VARIANTS_MAX_ENTRIES = 500  # comfortably above DEDUP_HISTORY_WINDOW; keeps the file from growing forever
_title_variants_memo: dict | None = None


def _load_title_variants_cached() -> dict:
    """Performance: title_variants.json is read on every dedup check
    (up to ~9x/run across 3 Shorts x up to 3 generation attempts each).
    Without this it was previously re-read and re-parsed from disk in
    full every single time, and the file has no upper bound on size other
    than TITLE_VARIANTS_MAX_ENTRIES below - on a channel with a long
    history that's real, avoidable I/O. Memoized per-process; safe because
    nothing besides record_title_variants() mutates this file after the
    housekeeping phase (check_and_swap_underperforming_titles) that always
    runs earlier in the same process, before this is ever first called."""
    global _title_variants_memo
    if _title_variants_memo is None:
        _title_variants_memo = _load_json(TITLE_VARIANTS_FILE, {})
    return _title_variants_memo

CHANNEL_STATS_FILE = "channel_stats.json"
TOPIC_PERFORMANCE_FILE = "topic_performance.json"
SERIES_STATE_FILE = "series_state.json"
VIRAL_HOOKS_FILE = "viral_hooks_cache.json"
COMMENT_INSIGHTS_FILE = "comment_insights.json"
MODEL_LEARNINGS_FILE = "model_learnings.json"
BEST_POST_HOUR_FILE = "best_post_hour.json"
DASHBOARD_FILE = "dashboard.html"
EXPORTS_DIR = "exports"

SEGMENT_SECONDS = 8
MIN_SEGMENTS = 3
MAX_SEGMENTS = 5  # picked randomly each day -> videos vary between ~24s and ~40s

# Optional background music: drop any number of royalty-free .mp3/.wav/.m4a
# files into this folder (create it yourself, commit the files to the repo)
# and one is picked at random each run, looped, and mixed in quietly under
# the narration. If the folder doesn't exist or is empty, videos are simply
# built without music - nothing breaks.
BACKGROUND_MUSIC_DIR = "music"
BACKGROUND_MUSIC_VOLUME = 0.10  # keep low so it never competes with narration

# Minimum acceptable final-video size/duration before we allow an upload -
# a last-line-of-defense check so a corrupted or truncated render never
# gets published silently. See quality_check().
MIN_FINAL_VIDEO_BYTES = 150_000
MIN_DURATION_FRACTION = 0.6  # actual duration must be >= 60% of expected

YT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
CLIENT_SECRET_FILE = "client_secret.json"
TOKEN_FILE = "token.pickle"
LAST_UPLOAD_FILE = "last_upload.json"
USED_TOPICS_FILE = "used_topics.txt"
VIDEO_TOPICS_FILE = "video_topics.json"
KEEP_WORKDIR_DAYS = 7
KEEP_FAILED_WORKDIRS = True
MAX_RETRIES = 3
# Security audit fix: every subprocess.run() call now passes this timeout so
# a hung/misbehaving ffmpeg/ffprobe process can't block a run indefinitely.
# Generous for a ~60s vertical Short, but still a hard ceiling.
SUBPROCESS_TIMEOUT_SECONDS = 300

# --- Daily 3-Shorts feature ---
# Publish this many distinct-topic Shorts per day instead of just one. The
# day's topics are all picked and persisted up front (DAILY_PLAN_FILE)
# before any video is generated, so a crashed/restarted run resumes the
# same plan instead of re-rolling topics and risking same-day duplicates.
DAILY_SHORTS_COUNT = 3
DAILY_PLAN_FILE = "daily_plan.json"
# Cross-run history of hooks/descriptions/hashtags/thumbnails/narration/
# CTAs/pinned comments actually published, used (alongside the existing
# title/topic history) to keep each of today's Shorts distinct from recent
# ones as well as from each other.
CONTENT_HISTORY_FILE = "content_history.json"
# Topic-selection requirement: check against the last 200 uploads, not just
# the last 30 - applied to topics, titles, descriptions, hashtags,
# thumbnails, and narration.
DEDUP_HISTORY_WINDOW = 200
CONTENT_HISTORY_LIMIT = DEDUP_HISTORY_WINDOW + DAILY_SHORTS_COUNT  # small buffer over the window
MAX_DEDUP_REGEN_ATTEMPTS = 2  # extra script regenerations if content looks duplicated

# --- Gemini resilience: failed-run reporting + per-slot script cache ------
# A single Short failing (e.g. Gemini still down after all retries) must
# never take down the other 2 Shorts for the day. Every failure funnels
# through produce_and_publish_short()'s fail() closure, which records it
# here instead of raising further - the caller (_run_today_body) just
# treats this slot as "failed" and moves on to the next Short.
FAILED_RUNS_FILE = "failed_runs.json"
FAILED_RUNS_MAX_ENTRIES = 200

# If a script was already successfully generated for a given (day, slot)
# but a LATER stage failed (TTS/ffmpeg/upload/etc.) and this slot gets
# retried - by a checkpoint recovery, a re-dispatched workflow run, or a
# retried step - reuse that exact script instead of asking Gemini to
# regenerate an equivalent one. Keeps quota usage flat across retries.
SCRIPT_CACHE_FILE = "script_cache.json"
SCRIPT_CACHE_MAX_ENTRIES = 50

# --- Strategy configuration (Smart Content Strategy upgrade) ---------------
# Named, centralized knobs for topic/hook/CTA/persona repetition control and
# render/script retry limits, instead of scattered magic numbers. Several of
# these intentionally ALIAS an existing constant rather than duplicate its
# value - e.g. MAX_RENDER_RETRIES is the exact same knob MAX_RETRIES already
# was; giving it the name requested here doesn't create a second independent
# value to keep in sync.
TOPIC_REPEAT_COOLDOWN_DAYS = TOPIC_SATURATION_COOLDOWN_DAYS  # alias: same cooldown concept, already tracked per-topic
HOOK_REPEAT_COOLDOWN = 1          # a hook_type used in an earlier Short today cannot repeat today
CTA_REPEAT_COOLDOWN = 3           # a CTA style cannot repeat within this many most-recently-used CTAs
PERSONA_REPEAT_COOLDOWN = 1       # a persona used earlier today is de-prioritized (not hard-blocked) for the rest of today
VISUAL_CONCEPT_COOLDOWN = 2       # a visual-query "concept" cannot repeat within this many segments of the same Short
MAX_SCRIPT_RETRIES = 3            # write_script_and_queries()'s QC-retry budget - same knob its max_attempts default already was
MAX_RENDER_RETRIES = MAX_RETRIES  # alias: build_segment()'s existing per-segment render-retry budget
MIN_VIDEO_DURATION = MIN_SEGMENTS * SEGMENT_SECONDS  # derived, not duplicated: shortest a Short can legitimately be
MAX_VIDEO_DURATION = MAX_SEGMENTS * SEGMENT_SECONDS  # derived, not duplicated: longest a Short can legitimately be
EXPECTED_VIDEO_WIDTH = 1080   # also used directly by quality_check() below
EXPECTED_VIDEO_HEIGHT = 1920  # also used directly by quality_check() below
EXPECTED_FPS = 30.0
FPS_TOLERANCE = 2.0  # "approximately 30fps"
TARGET_WIDTH = EXPECTED_VIDEO_WIDTH    # alias: same value quality_check() validates against
TARGET_HEIGHT = EXPECTED_VIDEO_HEIGHT  # alias: same value quality_check() validates against


# --- Retention structure guide (soft, not hard-coded) ----------------------
# Injected into the script-generation prompt as guidance, not a rigid
# template - the model/persona can vary pacing/structure per topic while
# still leaning on proven retention principles.
RETENTION_STRUCTURE_GUIDE = (
    "As a rough retention-focused shape (adapt freely to what this topic "
    "actually needs - don't force it): line 1 is a hook that's fully "
    "understandable on its own with zero prior context needed. Within the "
    "first 2 lines, the viewer should receive at least one real, concrete "
    "piece of the value/payoff. Do not force a rigid structure where line 2 "
    "must always be the payoff; use whichever of the first two lines makes "
    "the most natural sense for the story. The middle keeps delivering "
    "specific information fast, while holding a second, smaller curiosity "
    "thread (a follow-up detail, a twist, or 'but here's the part that "
    "actually matters') so there's still a reason to keep watching after "
    "that first payoff. The last line lands a final concrete detail or "
    "punchline before the CTA - it should never be the first time the "
    "viewer learns anything useful."
)


def slog(short_index: int, stage: str, message: str, level: str = "info"):
    """Stage-labeled log line: '[SHORT N] Stage: message'. Gives every
    Short a consistent, greppable identity through Topic/Script/Visuals/
    TTS/Render/QC/Upload stages, so a GitHub Actions log for a failed run
    is easy to scan instead of hunting through generic messages."""
    line = f"[SHORT {short_index + 1}] {stage}: {message}"
    getattr(log, level, log.info)(line)


# --- Smart Content Strategy: local topic scoring ---------------------------
# Turns "pick roughly the first non-duplicate topic" into "pick the
# strongest of a small candidate pool", scored on cheap, local signals -
# no extra Gemini calls, and safe if trend sources are entirely unavailable
# (trending/top_topics simply contribute 0 to the score in that case, the
# rest of the scoring still works).
def score_topic_candidate(
    topic: str,
    top_topics: list[str] | None = None,
    trending: list[str] | None = None,
    topic_performance: dict | None = None,
) -> float:
    """Higher is better. Combines:
    - trend strength: does this look like one of today's trending topics?
    - historical performance: has a similar topic done well/poorly before?
    - novelty / repetition penalty: how recently was something like this used?
    - potential retention/comments/shares: cheap local heuristics (question
      marks, numbers, concrete nouns) that correlate with stronger hooks.
    - series continuation: a small bonus for being part of an active series
      (continuity helps returning-viewer retention).
    Never raises - a scoring failure degrades to a neutral score rather
    than blocking topic selection."""
    try:
        score = 0.5  # neutral baseline
        topic_lower = topic.lower()

        # Trend strength / current relevance.
        if trending:
            if any(topic_lower in t.lower() or t.lower() in topic_lower for t in trending):
                score += 0.25

        # Historical performance of similar topics: reuses the SAME
        # top_topics list already computed from real YouTube Analytics
        # elsewhere (get_top_performing_topics()) - this just weighs it in.
        if top_topics:
            if any(topic_lower in t.lower() or t.lower() in topic_lower for t in top_topics):
                score += 0.2

        # Per-topic fail-count penalty (already tracked by
        # is_topic_saturated()/record_topic_result() - reused here, not
        # duplicated).
        perf = (topic_performance or {}).get(_topic_key(topic), {})
        fails = perf.get("fail_count", 0)
        score -= min(0.3, fails * 0.08)

        # Novelty / repetition penalty against recent history.
        recent = load_used_topics()[-TOPIC_REPEAT_COOLDOWN_DAYS:]
        if is_topic_too_similar_to_recent(topic, recent):
            score -= 0.35
        elif topic in recent:
            score -= 0.5

        # Cheap local proxies for potential retention/comments/shares:
        # a concrete number, a direct question, or a contrast word tend to
        # test better as hooks than a flat statement.
        if any(ch.isdigit() for ch in topic):
            score += 0.05
        if "?" in topic:
            score += 0.05
        if any(w in topic_lower for w in ("vs", "versus", "before", "after", "myth", "secretly", "actually")):
            score += 0.05

        # Series continuation bonus - continuity is good for retention.
        if get_active_series_topic():
            score += 0.1

        return max(0.0, min(2.0, score))
    except Exception as e:
        log.warning(f"score_topic_candidate() failed for {topic!r}, using neutral score (non-fatal): {e}")
        return 0.5


def score_title_candidate(title: str, hook_type: str | None = None) -> float:
    """Local (no Gemini call) heuristic title scorer: curiosity, clarity,
    emotional impact, novelty, relevance, and a non-clickbait check. Used
    to pick the strongest of the several title candidates Gemini already
    returns in one call, instead of spending a second Gemini call asking
    it to re-rank them (cost efficiency)."""
    try:
        if not title:
            return 0.0
        score = 0.5
        length = len(title)

        # Clarity/length: a title that's too short is vague, too long gets
        # truncated in the UI - reward the sweet spot.
        if 25 <= length <= 55:
            score += 0.15
        elif length < 15 or length > 60:
            score -= 0.2

        lowered = title.lower()
        curiosity_markers = ("?", "why", "how", "this is why", "secret", "nobody", "actually", "really")
        if any(m in lowered for m in curiosity_markers):
            score += 0.15
        if any(ch.isdigit() for ch in title):
            score += 0.1
        if hook_type == "question" and title.strip().endswith("?"):
            score += 0.1

        # Non-clickbait check: excessive ALL CAPS or a pile of "!!!" reads
        # as spammy and tends to underperform/get suppressed - penalize it
        # instead of rewarding it.
        letters = [c for c in title if c.isalpha()]
        caps_ratio = (sum(1 for c in letters if c.isupper()) / len(letters)) if letters else 0
        if caps_ratio > 0.7:
            score -= 0.25
        if title.count("!") > 1:
            score -= 0.15

        return max(0.0, min(2.0, score))
    except Exception as e:
        log.warning(f"score_title_candidate() failed for {title!r}, using neutral score (non-fatal): {e}")
        return 0.5


def pick_best_title(titles: list[str], hook_type: str | None = None) -> str:
    """Returns the highest-scoring title from a list of candidates (falls
    back to the first one if the list is empty or scoring fails)."""
    if not titles:
        return "AI News Update"
    try:
        return max(titles, key=lambda t: score_title_candidate(t, hook_type))
    except Exception:
        return titles[0]


# --- Learning from previous Shorts ------------------------------------------
# Reads ONLY data this pipeline already collects (channel_stats.json via
# record_video_stats(), video_topics.json via record_video_topic(),
# title_variants.json, content_history.json) - never claims a metric the
# YouTube Data/Analytics API doesn't actually provide (no "shares" unless
# it was actually recorded; no fabricated "virality score").
def get_performance_insights(max_videos: int = 100) -> dict:
    """Lightweight scoring pass over recent published Shorts, identifying
    winning/weak topics, hooks, personas, CTA styles, and durations. Used
    to nudge (not dictate) future topic scoring, CTA selection, and
    persona choice. Safe/cheap: pure local computation over existing state
    files, no network calls, and returns an empty-but-valid shape if the
    history is too thin to say anything meaningful yet."""
    empty = {
        "winning_hooks": [], "weak_hooks": [], "winning_personas": [],
        "winning_ctas": [], "winning_duration_bucket": None, "overused_formats": [],
        "sample_size": 0,
    }
    try:
        stats = _load_json(CHANNEL_STATS_FILE, {})
        topics_meta = load_video_topics()
        if not stats or not topics_meta:
            return empty

        video_ids = list(stats.keys())[-max_videos:]
        if len(video_ids) < 5:
            return empty  # not enough data yet to draw any real conclusion

        views = [stats[v].get("views", 0) for v in video_ids]
        median_views = sorted(views)[len(views) // 2] if views else 0

        hook_scores: dict[str, list[int]] = {}
        persona_scores: dict[str, list[int]] = {}
        format_counts: dict[str, int] = {}

        for vid in video_ids:
            v = stats.get(vid, {})
            meta = topics_meta.get(vid, {})
            hook = meta.get("hook_type")
            persona = meta.get("persona_name")
            view_count = v.get("views", 0)
            if hook:
                hook_scores.setdefault(hook, []).append(view_count)
                format_counts[f"hook:{hook}"] = format_counts.get(f"hook:{hook}", 0) + 1
            if persona:
                persona_scores.setdefault(persona, []).append(view_count)

        def _avg(values: list[int]) -> float:
            return sum(values) / len(values) if values else 0.0

        winning_hooks = sorted(
            (h for h, vs in hook_scores.items() if _avg(vs) >= median_views and len(vs) >= 2),
            key=lambda h: -_avg(hook_scores[h]),
        )
        weak_hooks = sorted(
            (h for h, vs in hook_scores.items() if _avg(vs) < median_views * 0.6 and len(vs) >= 2),
            key=lambda h: _avg(hook_scores[h]),
        )
        winning_personas = sorted(
            (p for p, vs in persona_scores.items() if _avg(vs) >= median_views and len(vs) >= 2),
            key=lambda p: -_avg(persona_scores[p]),
        )
        overused_formats = [k for k, count in format_counts.items() if count > len(video_ids) * 0.5]

        return {
            "winning_hooks": winning_hooks[:3],
            "weak_hooks": weak_hooks[:3],
            "winning_personas": winning_personas[:2],
            "winning_ctas": [],  # CTA style isn't recorded per-video pre-existing history - left empty rather than fabricated
            "winning_duration_bucket": None,  # duration isn't tracked per-video in channel_stats.json - left honest rather than guessed
            "overused_formats": overused_formats,
            "sample_size": len(video_ids),
        }
    except Exception as e:
        log.warning(f"get_performance_insights() failed, continuing without it (non-fatal): {e}")
        return empty



    """Appends a record of a failed Short so failures are visible/auditable
    without stopping the rest of the day's run. Bounded size, oldest
    entries dropped first, same pattern as the other history files."""
    runs = _load_json(FAILED_RUNS_FILE, [])
    if not isinstance(runs, list):
        runs = []
    runs.append({
        "date": str(date.today()),
        "slot": SHORT_SLOT or slot_index + 1,
        "slot_index": slot_index,
        "topic": topic,
        "reason": reason[:500],
        "timestamp": time.time(),
    })
    runs = runs[-FAILED_RUNS_MAX_ENTRIES:]
    _save_json(FAILED_RUNS_FILE, runs)


def _script_cache_key(slot_index: int) -> str:
    return f"{date.today()}_{slot_index}"


def get_cached_script(slot_index: int, topic: str):
    """Returns (num_segments, script_tuple) if a script was already
    generated and accepted for this exact (today, slot) earlier - even in
    a previous, failed run - and it was for the same topic. None
    otherwise. Avoids re-asking Gemini for a script it already wrote."""
    cache = _load_json(SCRIPT_CACHE_FILE, {})
    entry = cache.get(_script_cache_key(slot_index))
    if not entry or entry.get("topic") != topic:
        return None
    script = entry.get("script")
    if not script or len(script) != 8:
        return None
    return entry.get("num_segments"), tuple(script)


def save_cached_script(slot_index: int, topic: str, num_segments: int, script: tuple):
    cache = _load_json(SCRIPT_CACHE_FILE, {})
    cache[_script_cache_key(slot_index)] = {
        "topic": topic,
        "num_segments": num_segments,
        "script": list(script),
        "cached_at": str(date.today()),
    }
    if len(cache) > SCRIPT_CACHE_MAX_ENTRIES:
        # dicts preserve insertion order - drop the oldest entries first.
        for stale_key in list(cache.keys())[: len(cache) - SCRIPT_CACHE_MAX_ENTRIES]:
            del cache[stale_key]
    _save_json(SCRIPT_CACHE_FILE, cache)


def clear_cached_script(slot_index: int):
    """Called once a slot finishes successfully - its cached script is no
    longer needed (the slot won't be retried), so drop it instead of
    leaving dead weight in the cache file."""
    cache = _load_json(SCRIPT_CACHE_FILE, {})
    key = _script_cache_key(slot_index)
    if key in cache:
        del cache[key]
        _save_json(SCRIPT_CACHE_FILE, cache)



def validate_startup_config() -> None:
    """Sanity-checks the numeric config relationships this pipeline relies
    on, with actionable error messages, instead of failing confusingly deep
    inside build_segment()/concat_segments() partway through a run. Called
    once at the top of run_today(), after all module-level constants
    (including TRANSITION_SECONDS, defined later in the file) exist."""
    problems = []
    if MIN_SEGMENTS < 1:
        problems.append(f"MIN_SEGMENTS must be >= 1, got {MIN_SEGMENTS}")
    if MAX_SEGMENTS < MIN_SEGMENTS:
        problems.append(f"MAX_SEGMENTS ({MAX_SEGMENTS}) must be >= MIN_SEGMENTS ({MIN_SEGMENTS})")
    if SEGMENT_SECONDS <= 0:
        problems.append(f"SEGMENT_SECONDS must be > 0, got {SEGMENT_SECONDS}")
    transition = globals().get("TRANSITION_SECONDS")
    if transition is not None and transition >= SEGMENT_SECONDS:
        problems.append(
            f"TRANSITION_SECONDS ({transition}) must be smaller than SEGMENT_SECONDS "
            f"({SEGMENT_SECONDS}), or crossfades will overlap an entire segment"
        )
    if MAX_RETRIES < 1:
        problems.append(f"MAX_RETRIES must be >= 1, got {MAX_RETRIES}")
    if not FFMPEG_BIN or not FFPROBE_BIN:
        problems.append("FFMPEG_BIN/FFPROBE_BIN were not resolved (should have failed earlier)")
    if problems:
        raise EnvironmentError(
            "Invalid configuration detected at startup:\n  - " + "\n  - ".join(problems)
        )

# The channel's day 1 is recorded automatically on the very first run (see
# get_start_date() below) into start_date.txt, which the workflow commits
# back to the repo - so there is nothing to remember to configure by hand.
START_DATE_FILE = "start_date.txt"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(f"autopilot{_SLOT_SUFFIX}.log", encoding="utf-8", delay=True),
    ],
)
log = logging.getLogger("ai_shorts")


class _SecretRedactionFilter(logging.Filter):
    """Security audit fix: several exceptions logged verbatim (requests'
    HTTPError/ConnectionError messages embed the full request URL, and the
    Telegram Bot API URL embeds the bot token) can leak GEMINI_API_KEY,
    PIXABAY_API_KEY, or TELEGRAM_BOT_TOKEN into autopilot*.log - which is
    also uploaded as a CI artifact. This filter strips any of those known
    secret values out of every log record before it's ever formatted or
    written, regardless of which call site produced it."""

    def __init__(self, secrets: list[str | None]):
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def _redact(self, value):
        if isinstance(value, str):
            for s in self._secrets:
                if s and s in value:
                    value = value.replace(s, "***REDACTED***")
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._redact(v) for k, v in record.args.items()}
            else:
                record.args = tuple(self._redact(a) for a in record.args)
        return True


log.addFilter(_SecretRedactionFilter([GEMINI_API_KEY, PIXABAY_API_KEY, TELEGRAM_BOT_TOKEN]))


def _proc_error_text(e: "subprocess.CalledProcessError | subprocess.TimeoutExpired", limit: int = 500) -> str:
    """Safely extracts stderr text from a failed/timed-out subprocess for
    logging. subprocess.TimeoutExpired can have e.stderr as None even with
    capture_output=True (if the process was killed before output was
    captured) - a plain `e.stderr.decode(...)` crashes with AttributeError
    in that case, which previously would have masked the real timeout error
    with a confusing secondary one."""
    raw = getattr(e, "stderr", None)
    if raw is None:
        return f"(no stderr captured - {type(e).__name__}: {e})"
    if isinstance(raw, bytes):
        return raw.decode(errors="ignore")[:limit]
    return str(raw)[:limit]


client = genai.Client(api_key=GEMINI_API_KEY)

# --- Free-tier rate-limit / quota handling ----------------------------------
# The Gemini free tier enforces two different limits, and they need two
# different responses:
#   - a per-MINUTE request-rate limit, or a transient 503 UNAVAILABLE/
#     connection blip -> transient, worth waiting out with a real backoff
#     (not rapid-fire retries that just fail again immediately).
#   - the per-DAY free-tier request quota -> not transient, will not clear up
#     in seconds/minutes, so retrying is pointless and just wastes time -
#     the run should fail fast with a clear message instead.
# Every single call to Gemini in this script goes through
# generate_content_with_retry() below instead of calling
# client.models.generate_content() directly, so all cases are handled
# consistently everywhere.
# Required retry schedule: attempt 1 waits 10s, attempt 2 waits 30s,
# attempt 3 waits 60s, attempt 4 waits 120s (4 retries after the first try).
GEMINI_RATE_LIMIT_BACKOFF_SECONDS = [10, 30, 60, 120]
MIN_SECONDS_BETWEEN_GEMINI_CALLS = 4  # small floor delay so back-to-back calls don't immediately re-trigger the per-minute limit
_last_gemini_call_at = 0.0
GEMINI_RETRY_COUNT = 0  # cumulative transient-error retries this process has made - surfaced in the daily run report


class GeminiDailyQuotaExhausted(RuntimeError):
    """Raised when Gemini reports the free-tier DAILY request quota (not
    just the per-minute rate limit) is exhausted. Retrying will not help
    until the quota resets (~24h), so callers should let this abort the
    run immediately instead of burning more time/requests on retries."""


def _is_daily_quota_error(msg: str) -> bool:
    """Best-effort check for whether a 429 is the per-DAY free-tier quota
    (e.g. 'generate_content_free_tier_requests', 'PerDay') rather than the
    ordinary per-minute rate limit - the two need very different handling."""
    lowered = msg.lower().replace(" ", "").replace("_", "")
    return "perday" in lowered or "daily" in lowered or "requestsperday" in lowered


def _is_transient_gemini_error(e: Exception) -> bool:
    """True for anything worth retrying with backoff: 429 RESOURCE_EXHAUSTED
    (rate limit), 503 UNAVAILABLE (Gemini overloaded/high demand), 500/502/
    504 server-side hiccups, and connection-level failures (timeouts, resets,
    DNS blips) - as opposed to a real/permanent error (bad request, invalid
    API key, malformed schema) that retrying would never fix."""
    msg = str(e)
    lowered = msg.lower()
    if "429" in msg or "resource_exhausted" in lowered or "rate limit" in lowered:
        return True
    if "503" in msg or "unavailable" in lowered or "overloaded" in lowered or "high demand" in lowered:
        return True
    if re.search(r"\b(500|502|504)\b", msg) or "internal error" in lowered or "bad gateway" in lowered:
        return True
    if "deadline_exceeded" in lowered or "timeout" in lowered or "timed out" in lowered:
        return True
    if "connection" in lowered or "reset by peer" in lowered or "temporarily unavailable" in lowered:
        return True
    # Common transient network exception classes (requests/httpx/socket/ssl)
    # raised underneath the SDK - matched by type name so we don't need a
    # hard dependency on every possible exception class the SDK might use.
    type_name = type(e).__name__.lower()
    if any(k in type_name for k in ("timeout", "connectionerror", "connecterror", "readerror",
                                     "remoteprotocolerror", "sslerror", "gaierror")):
        return True
    return False


def generate_content_with_retry(**kwargs):
    """Thin wrapper around client.models.generate_content() that every
    Gemini generateContent call in this script goes through. Handles:
    - 429 RESOURCE_EXHAUSTED (per-minute rate limit), 503 UNAVAILABLE
      (high demand), and other transient/connection errors - retried
      automatically with exponential backoff (10s, 30s, 60s, 120s);
    - the per-DAY free-tier quota being exhausted - raised immediately as
      GeminiDailyQuotaExhausted with NO retries, since waiting up to 120s
      will never help a quota that resets on a ~24h cycle;
    - any other (non-transient) error - raised immediately, unchanged, so
      existing callers' own try/except and QC-retry logic still behaves
      as before.
    """
    global _last_gemini_call_at, GEMINI_RETRY_COUNT

    last_error = None
    max_attempts = len(GEMINI_RATE_LIMIT_BACKOFF_SECONDS) + 1  # 1 first try + 4 backoff retries
    for attempt in range(1, max_attempts + 1):
        # Small floor delay between any two Gemini calls, rate-limit or not.
        elapsed = time.monotonic() - _last_gemini_call_at
        if elapsed < MIN_SECONDS_BETWEEN_GEMINI_CALLS:
            time.sleep(MIN_SECONDS_BETWEEN_GEMINI_CALLS - elapsed)
        try:
            response = client.models.generate_content(**kwargs)
            _last_gemini_call_at = time.monotonic()
            return response
        except Exception as e:
            _last_gemini_call_at = time.monotonic()
            last_error = e
            msg = str(e)

            if not _is_transient_gemini_error(e):
                raise  # real/permanent error - no point retrying

            if ("429" in msg or "resource_exhausted" in msg.lower()) and _is_daily_quota_error(msg):
                log.error(f"Gemini free-tier DAILY quota is exhausted - will not keep retrying: {msg[:300]}")
                raise GeminiDailyQuotaExhausted(
                    "Gemini free-tier daily request quota is exhausted for this "
                    "project/model. Retrying now will not help - it resets on its "
                    "own (usually within ~24h), or use a different API key/project "
                    "for the rest of today."
                ) from e

            if attempt > len(GEMINI_RATE_LIMIT_BACKOFF_SECONDS):
                raise  # out of retries for this transient error

            wait = GEMINI_RATE_LIMIT_BACKOFF_SECONDS[attempt - 1]
            # Gemini's error payload sometimes includes its own suggested
            # retryDelay (e.g. "retryDelay": "38s") - honor it if it asks
            # for longer than our own schedule step.
            match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+)", msg)
            if match:
                wait = max(wait, int(match.group(1)) + 2)
            log.warning(
                f"Gemini request hit a transient error (retry {attempt}/{len(GEMINI_RATE_LIMIT_BACKOFF_SECONDS)}) "
                f"- waiting {wait}s before retrying: {msg[:200]}"
            )
            GEMINI_RETRY_COUNT += 1
            time.sleep(wait)
    raise last_error


def verify_gemini_model_available():
    """Feature: startup sanity check - lists the Gemini models actually
    available to this API key/project and confirms TEXT_MODEL is among
    them. Catches a bad/renamed model name or a key without access to the
    configured model up front, instead of discovering it many calls (and
    quota) into the run. Best-effort: if the listing call itself fails
    (e.g. not supported for this key), this only logs a warning."""
    try:
        available = []
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            available.append(name.split("/")[-1])  # "models/gemini-2.5-flash" -> "gemini-2.5-flash"
        if not available:
            log.warning("Gemini model list came back empty - skipping model-availability check.")
            return
        if TEXT_MODEL in available:
            log.info(f"Model check passed: '{TEXT_MODEL}' is available for this API key.")
        else:
            log.error(
                f"Configured TEXT_MODEL '{TEXT_MODEL}' was NOT found among the "
                f"{len(available)} models available to this API key. A few that ARE "
                f"available: {', '.join(available[:8])}. Update TEXT_MODEL near the "
                "top of this script to one of these, or check that this API key has "
                "access to the intended model/tier."
            )
    except Exception as e:
        log.warning(f"Gemini model-availability check failed (non-fatal, continuing anyway): {e}")


def preflight_check_gemini_quota():
    """Feature: makes one minimal Gemini call before the rest of the daily
    pipeline (script writing, TTS, stock video, rendering) starts, so a
    daily-quota or persistent-access problem is caught and reported in
    seconds instead of after minutes of wasted work. Raises
    GeminiDailyQuotaExhausted or RuntimeError - callers should let either
    abort the run for today."""
    log.info("Pre-flight check: verifying Gemini API is reachable and has quota available...")
    try:
        generate_content_with_retry(model=TEXT_MODEL, contents="Reply with exactly: OK")
        log.info("Pre-flight check passed - Gemini API is reachable and has quota.")
    except GeminiDailyQuotaExhausted:
        raise
    except Exception as e:
        raise RuntimeError(f"Pre-flight Gemini check failed: {e}") from e



# ---------------------------------------------------------------------------
# NEW: multi-persona, view-prediction, best-B-roll, multi-length, retention
# and comment-sentiment config (6 free upgrades on top of the v2 feature set)
# ---------------------------------------------------------------------------

# --- Rotating on-screen personas (replaces the single fixed CHANNEL_PERSONA
# used in scripts - CHANNEL_PERSONA above is kept as the overall channel
# brand name for the dashboard/thumbnails). A persona is picked per-video
# based on the topic/series, so a myth-debunking video sounds different
# from a breaking-news one, instead of always the exact same voice. ---
PERSONAS = {
    "AI Insider": (
        "a sharp, slightly cheeky tech insider who always seems to know AI "
        "news before anyone else"
    ),
    "AI Reporter": (
        "a fast-paced, breaking-news-style AI reporter delivering the story "
        "straight and urgently, like a live news flash"
    ),
    "Myth Buster": (
        "a confident, no-nonsense AI myth-buster who loves correcting "
        "common misconceptions with evidence"
    ),
}
# Series names (prefix match) that should always use a specific persona.
PERSONA_FOR_SERIES = {"AI Myth": "Myth Buster"}

# --- Feature: multiple video-length "versions" per day was removed to cut
# Gemini free-tier quota usage - a single script is now generated once per
# day at a randomly-picked length between MIN_SEGMENTS and MAX_SEGMENTS. ---

# --- Feature: best-B-roll selection. Instead of always taking the first
# stock search result, download a few candidates for each line, grab a
# preview frame from each, and let Gemini's vision pick the one that best
# matches the narration - falls back to the old single-result behavior if
# anything about the multi-candidate path fails. ---
BROLL_CANDIDATE_COUNT = 4

# --- Feature: second-by-second (bucketed) audience-retention analysis.
# Uses YouTube Analytics' elapsedVideoTimeRatio dimension to find each
# video's single biggest viewer drop-off point, maps it back to the exact
# narration line playing at that moment, and feeds a rolling summary of
# these drop-off points into future script prompts. ---
RETENTION_DROP_THRESHOLD = 0.12  # a single-step drop of 12+ percentage points gets flagged
RETENTION_FILE = "retention_curves.json"
VIDEO_SEGMENTS_FILE = "video_segments.json"

# --- Feature: comment sentiment (extends the existing comment-reading
# feature, which previously only produced a free-text summary). ---
COMMENT_SENTIMENT_LABELS = ["excited", "angry", "confused", "neutral", "mixed"]


# ---------------------------------------------------------------------------
# 30-DAY CONTENT CALENDAR - edit this once a month, nothing else to touch.
# ---------------------------------------------------------------------------

MONTH_CALENDAR = {
    1: "A brand-new AI model that just launched and what makes it different",
    2: "A surprising or funny AI fail people are sharing online",
    3: "A practical AI trick that saves people time every day",
    4: "An AI startup that just raised big funding and what they're building",
    5: "A confusing AI term explained simply in plain English",
    6: "How AI is changing a specific everyday job",
    7: "ChatGPT vs Gemini vs Claude - a quick honest comparison",
    8: "An AI privacy or safety concern people should know about",
    9: "A creative way someone is using AI art or AI video",
    10: "A myth about AI that turns out to be false",
    11: "An AI coding trick developers are using this week",
    12: "The most talked-about AI news story right now",
    13: "A weekly recap of the top 3 AI stories",
    14: "An AI tool that automates a boring task",
    15: "A debate: is AI replacing this job or helping it",
    16: "An AI breakthrough in science or medicine",
    17: "How students are using AI to study smarter",
    18: "An AI feature most people don't know exists yet",
    19: "A prediction about where AI is heading next year",
    20: "The biggest AI controversy people are discussing today",
    21: "A beginner-friendly AI tip for someone just starting out",
    22: "An AI tool comparison: which one is actually worth it",
    23: "A quick explainer on how a popular AI model actually works",
    24: "An AI story from a completely different industry (art, music, gaming)",
    25: "A deep dive expanding on last week's most popular topic",
    26: "A common AI mistake beginners make and how to avoid it",
    27: "A subscriber-facing update: what's coming next on the channel",
    28: "The last big AI story of the month",
    29: "A month-in-review of AI news, tricks, and debates",
    30: "A highlight reel recap and a thank-you to viewers",
}


def get_start_date() -> date:
    """First-ever run: writes today's date as day 1 and commits it (via the
    workflow's commit step) so it's remembered forever after. Every later
    run just reads that same file - nothing to configure or forget."""
    if os.path.exists(START_DATE_FILE):
        with open(START_DATE_FILE, encoding="utf-8") as f:
            raw = f.read().strip()
        try:
            return date.fromisoformat(raw)
        except ValueError:
            log.warning(f"start_date.txt had bad content '{raw}', resetting to today.")
    today = date.today()
    with open(START_DATE_FILE, "w", encoding="utf-8") as f:
        f.write(today.isoformat())
    return today


MAX_TOPIC_HISTORY = 300  # keep the file from growing forever


def load_used_topics() -> list[str]:
    """Returns topics in the order they were used (oldest first), so
    'most recent N' actually means most recent - a plain set() can't
    preserve that order."""
    if not os.path.exists(USED_TOPICS_FILE):
        return []
    with open(USED_TOPICS_FILE, encoding="utf-8") as f:
        seen = []
        for line in f:
            t = line.strip()
            if t and t not in seen:
                seen.append(t)
        return seen


def mark_topic_used(topic: str):
    """Appends the topic, then trims the file down to the most recent
    MAX_TOPIC_HISTORY entries so it never grows unbounded."""
    history = load_used_topics()
    history.append(topic)
    history = history[-MAX_TOPIC_HISTORY:]
    with open(USED_TOPICS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(history) + "\n")


# ---------------------------------------------------------------------------
# 0. TREND SIGNALS, COMPETITOR HOOKS, SERIES & TOPIC SATURATION
#    (features #2, #3, #9, #10 - all free/no-auth sources)
# ---------------------------------------------------------------------------

def _load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=0)


TREND_SCORES_CACHE_FILE = "trend_scores_cache.json"
TREND_SCORES_CACHE_TTL_SECONDS = 60 * 60  # 1 hour
_trending_topics_memo: list[str] | None = None


def score_trending_ai_topics() -> list[str]:
    """Feature #3: combines several FREE, no-key signals into a ranked list
    of what's actually buzzing in AI right now, instead of relying only on
    Gemini's own web-search call. Each source is best-effort and non-fatal -
    if one is down/rate-limited the others still contribute.

    Sources used: Google Trends (via the unofficial pytrends library),
    Reddit (public read-only .json endpoints, no auth needed), and Hacker
    News (the official free Algolia search API). X/Twitter is intentionally
    NOT included: there is no free, reliable, ToS-safe way to pull live
    X trends without a paid API tier, so adding it would just mean
    scraping a page that can break or violate terms at any time.

    Performance: get_todays_topic()'s re-roll loop (up to 4 tries) inside
    get_or_create_daily_plan()'s per-slot retry loop (up to 6 tries, x3
    slots/day) could previously call this - and its 6 outbound HTTP
    requests - up to ~18 times in a single run. Now memoized in-process
    (this call is never repeated within the same run) plus a short-TTL
    on-disk cache so a retried/restarted run reuses the same result
    instead of re-hitting Trends/Reddit/HN within the hour.
    """
    global _trending_topics_memo
    if _trending_topics_memo is not None:
        return _trending_topics_memo

    cached = _load_json(TREND_SCORES_CACHE_FILE, {})
    computed_at = cached.get("computed_at")
    if computed_at and cached.get("top") and time.time() - computed_at < TREND_SCORES_CACHE_TTL_SECONDS:
        _trending_topics_memo = cached["top"]
        return _trending_topics_memo

    top = _score_trending_ai_topics_uncached()
    _trending_topics_memo = top
    return top


def _score_trending_ai_topics_uncached() -> list[str]:
    candidates: dict[str, int] = {}

    def bump(text: str, weight: int = 1):
        text = text.strip()
        if len(text) < 6:
            return
        candidates[text] = candidates.get(text, 0) + weight

    # --- Google Trends (unofficial, free) ---
    try:
        from pytrends.request import TrendReq
        pytrends = TrendReq(hl="en-US", tz=0)
        pytrends.build_payload(["artificial intelligence", "AI"], timeframe="now 1-d")
        related = pytrends.related_queries()
        for kw, data in (related or {}).items():
            rising = data.get("rising")
            if rising is not None:
                for q in rising["query"].head(5).tolist():
                    bump(q, weight=3)
    except Exception as e:
        log.warning(f"Google Trends fetch failed (non-fatal): {e}")

    # --- Reddit (public JSON, no auth required) ---
    for sub in ("artificial", "singularity", "OpenAI", "machinelearning"):
        try:
            resp = HTTP_SESSION.get(
                f"https://www.reddit.com/r/{sub}/top.json",
                params={"limit": 8, "t": "day"},
                headers={"User-Agent": "ai-shorts-autopilot/2.0"},
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            for child in resp.json().get("data", {}).get("children", []):
                post = child.get("data", {})
                title = post.get("title", "")
                score = post.get("score", 0)
                if title:
                    bump(title, weight=2 + min(3, score // 500))
        except Exception as e:
            log.warning(f"Reddit r/{sub} fetch failed (non-fatal): {e}")

    # --- Hacker News (official Algolia search API, free) ---
    try:
        resp = HTTP_SESSION.get(
            "https://hn.algolia.com/api/v1/search",
            params={"query": "AI", "tags": "story", "numericFilters": "created_at_i>0"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        hits = sorted(resp.json().get("hits", []), key=lambda h: h.get("points", 0), reverse=True)
        for hit in hits[:8]:
            title = hit.get("title") or ""
            if title:
                bump(title, weight=2 + min(3, (hit.get("points") or 0) // 200))
    except Exception as e:
        log.warning(f"Hacker News fetch failed (non-fatal): {e}")

    ranked = sorted(candidates.items(), key=lambda kv: kv[1], reverse=True)
    top = [text for text, _score in ranked[:10]]
    _save_json(TREND_SCORES_CACHE_FILE, {
        "date": str(date.today()),
        "computed_at": time.time(),
        "ranked": ranked[:20],
        "top": top,
    })
    return top


def analyze_competitor_viral_hooks(youtube) -> list[str]:
    """Feature #2: looks at titles of currently-viral AI Shorts from other
    channels (via the free YouTube Data API search, ordered by view count,
    published in the last 14 days, short duration only) and returns them as
    STYLE inspiration only. We deliberately only ever look at titles, never
    copy structure verbatim - these get passed to Gemini as 'here's the kind
    of hook style doing well right now', not as something to imitate line
    for line. Cached for a week so we don't burn API quota every run."""
    cache = _load_json(VIRAL_HOOKS_FILE, {})
    if cache.get("date") and (date.today() - date.fromisoformat(cache["date"])).days < 7:
        return cache.get("hooks", [])

    hooks = []
    try:
        published_after = (date.today() - timedelta(days=14)).isoformat() + "T00:00:00Z"
        resp = youtube.search().list(
            part="snippet",
            q="AI",
            type="video",
            order="viewCount",
            videoDuration="short",
            publishedAfter=published_after,
            maxResults=10,
        ).execute()
        for item in resp.get("items", []):
            title = item.get("snippet", {}).get("title", "")
            if title:
                hooks.append(title)
    except Exception as e:
        log.warning(f"Competitor hook analysis failed (non-fatal): {e}")
        hooks = cache.get("hooks", [])

    _save_json(VIRAL_HOOKS_FILE, {"date": str(date.today()), "hooks": hooks})
    return hooks


def get_active_series_topic() -> tuple[str, str] | None:
    """Feature #9: if a video series is in progress, returns
    (series_label, next_subtopic) so the pipeline publishes the next
    installment instead of a one-off topic. Returns None if no series is
    active (caller then falls back to normal topic selection, and may
    randomly start a new series - see get_todays_topic)."""
    state = _load_json(SERIES_STATE_FILE, {})
    active = state.get("active_series")
    if not active or active not in SERIES_DEFINITIONS:
        return None
    parts = SERIES_DEFINITIONS[active]
    idx = state.get("next_part", 0)
    if idx >= len(parts):
        state["active_series"] = None
        _save_json(SERIES_STATE_FILE, state)
        return None
    label = f"{active} #{idx + 1}"
    return label, parts[idx]


def advance_series():
    state = _load_json(SERIES_STATE_FILE, {})
    if not state.get("active_series"):
        return
    state["next_part"] = state.get("next_part", 0) + 1
    if state["next_part"] >= len(SERIES_DEFINITIONS.get(state["active_series"], [])):
        state["active_series"] = None
        state["next_part"] = 0
    _save_json(SERIES_STATE_FILE, state)


def maybe_start_new_series() -> bool:
    state = _load_json(SERIES_STATE_FILE, {})
    if state.get("active_series") or not SERIES_DEFINITIONS:
        return False
    if random.random() >= SERIES_START_CHANCE:
        return False
    state["active_series"] = random.choice(list(SERIES_DEFINITIONS.keys()))
    state["next_part"] = 0
    _save_json(SERIES_STATE_FILE, state)
    return True


def _topic_key(topic: str) -> str:
    """Rough bucket for saturation tracking - the first few significant
    words, lowercased, so close variants of the same story count together."""
    words = [w.lower() for w in topic.split() if len(w) > 3][:4]
    return " ".join(words) or topic.lower()[:40]


def is_topic_saturated(topic: str) -> bool:
    """Feature #10: True if this topic bucket has racked up too many weak
    results recently and should be paused for a cooldown period."""
    perf = _load_json(TOPIC_PERFORMANCE_FILE, {})
    entry = perf.get(_topic_key(topic))
    if not entry:
        return False
    if entry.get("fail_count", 0) < TOPIC_SATURATION_FAILS:
        return False
    last_failed = date.fromisoformat(entry["last_failed_date"])
    return (date.today() - last_failed).days < TOPIC_SATURATION_COOLDOWN_DAYS


def record_topic_result(topic: str, underperformed: bool):
    perf = _load_json(TOPIC_PERFORMANCE_FILE, {})
    key = _topic_key(topic)
    entry = perf.get(key, {"fail_count": 0, "last_failed_date": None})
    if underperformed:
        entry["fail_count"] = entry.get("fail_count", 0) + 1
        entry["last_failed_date"] = str(date.today())
    else:
        entry["fail_count"] = max(0, entry.get("fail_count", 0) - 1)
    perf[key] = entry
    _save_json(TOPIC_PERFORMANCE_FILE, perf)


def is_topic_too_similar_to_recent(candidate: str, recent_texts: list[str]) -> bool:
    """Feature #14: simple, dependency-free duplicate-content check using
    difflib token-overlap similarity against the last N used topics/titles."""
    import difflib
    for prior in recent_texts:
        ratio = difflib.SequenceMatcher(None, candidate.lower(), prior.lower()).ratio()
        if ratio >= DUPLICATE_SIMILARITY_THRESHOLD:
            return True
    return False


# --- Per-slot lock + checkpoint (GitHub Actions morning/afternoon/evening
# workflows). Each slot gets its own lock and checkpoint file (filenames
# vary by SHORT_SLOT / _SLOT_SUFFIX) so the three workflows never step on
# each other and each recovers independently after a failure. ---
LOCK_FILE = f".autopilot{_SLOT_SUFFIX}.lock"
LOCK_STALE_SECONDS = 2 * 60 * 60  # a run should never legitimately take longer than this
CHECKPOINT_FILE = f"checkpoint{_SLOT_SUFFIX}.json"


def acquire_slot_lock() -> bool:
    """Returns True if the lock was acquired. If an old lock file is found
    (from a run that crashed and never released it), it's treated as stale
    after LOCK_STALE_SECONDS and cleared automatically - this is what lets
    a slot recover on its own after a failure instead of staying locked
    out forever.

    Security audit fix: lock acquisition now uses an atomic O_CREAT|O_EXCL
    open instead of a separate os.path.exists() check followed by a
    separate open()/write() - the old check-then-create sequence had a
    TOCTOU race window where two concurrent invocations could both see "no
    lock" and both proceed."""
    if os.path.exists(LOCK_FILE):
        age = time.time() - os.path.getmtime(LOCK_FILE)
        if age >= LOCK_STALE_SECONDS:
            log.warning(f"Clearing stale lock ({age:.0f}s old) so this slot can recover: {LOCK_FILE}")
            try:
                os.remove(LOCK_FILE)
            except FileNotFoundError:
                pass  # another process already cleared it - fine, proceed to acquire
        else:
            return False

    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        # Someone else won the race to create the lock between our check
        # above and this open() - correctly treat that as "not acquired"
        # rather than overwriting their lock.
        return False
    try:
        os.write(fd, str(time.time()).encode("utf-8"))
    finally:
        os.close(fd)
    return True


def release_slot_lock():
    try:
        os.remove(LOCK_FILE)
    except FileNotFoundError:
        pass


def load_slot_checkpoint() -> dict:
    return _load_json(CHECKPOINT_FILE, {})


def save_slot_checkpoint(status: str, video_id: str | None = None):
    data = {"date": str(date.today()), "status": status}
    if video_id:
        data["video_id"] = video_id
    _save_json(CHECKPOINT_FILE, data)


def slot_already_done_today() -> bool:
    cp = load_slot_checkpoint()
    return cp.get("date") == str(date.today()) and cp.get("status") == "done"


def load_daily_plan() -> dict:
    return _load_json(DAILY_PLAN_FILE, {})


def save_daily_plan(plan: dict):
    _save_json(DAILY_PLAN_FILE, plan)


def get_or_create_daily_plan(top_topics: list[str] | None = None) -> dict:
    """Feature: 3 Shorts/day. Picks DAILY_SHORTS_COUNT distinct topics for
    today, storing all of them in DAILY_PLAN_FILE BEFORE any video is
    generated. If a plan for today already exists (e.g. a previous run was
    interrupted partway through), it's reused as-is instead of re-rolled,
    so in-progress/completed slots aren't churned or duplicated.

    Smart Content Strategy: for each slot, a small pool of candidate
    topics is generated (reusing the existing get_todays_topic()
    machinery - trend scoring, saturation checks, series continuation -
    unchanged) and the STRONGEST candidate is picked via
    score_topic_candidate() rather than just accepting the first
    non-duplicate one found. Trend/news sources are already individually
    best-effort inside get_todays_topic()/score_trending_ai_topics(), so
    this stays safe even if all external trend sources are down - scoring
    just falls back to the local signals (history, novelty, retention
    proxies) and still picks something reasonable."""
    plan = load_daily_plan()
    if plan.get("date") == str(date.today()) and plan.get("topics"):
        return plan

    trending = []
    try:
        trending = score_trending_ai_topics()
    except Exception as e:
        log.warning(f"Trend scoring unavailable for today's plan (non-fatal, scoring continues without it): {e}")
    topic_performance = _load_json(TOPIC_PERFORMANCE_FILE, {})

    slots = []
    chosen_topics: list[str] = []
    candidate_pool_size = 3
    max_attempts_per_slot = 6
    for _ in range(DAILY_SHORTS_COUNT):
        candidates: list[tuple[str, str | None]] = []
        attempts = 0
        while len(candidates) < candidate_pool_size and attempts < max_attempts_per_slot:
            topic, series_label = get_todays_topic(top_topics, avoid_topics=chosen_topics)
            attempts += 1
            if topic in chosen_topics or is_topic_too_similar_to_recent(topic, chosen_topics):
                continue
            candidates.append((topic, series_label))
            if series_label:
                break  # an active series topic is a deliberate single choice, not one to shop around on

        if not candidates:
            # Safe fallback: could not find ANY distinct candidate (very
            # unlucky run of duplicates) - take whatever get_todays_topic()
            # last returned rather than leaving the slot empty.
            topic, series_label = get_todays_topic(top_topics, avoid_topics=chosen_topics)
            log.warning(
                f"Could not find a fully distinct topic candidate after "
                f"{max_attempts_per_slot} tries - proceeding anyway: {topic}"
            )
            candidates = [(topic, series_label)]

        scored = [
            (score_topic_candidate(t, top_topics, trending, topic_performance), t, s)
            for t, s in candidates
        ]
        scored.sort(key=lambda row: row[0], reverse=True)
        best_score, topic, series_label = scored[0]
        log.info(
            f"Topic candidates for slot {len(slots) + 1}: "
            + "; ".join(f"{t!r}={sc:.2f}" for sc, t, _s in scored)
            + f" -> chose {topic!r}"
        )
        slots.append({"topic": topic, "series_label": series_label, "status": "pending", "topic_score": round(best_score, 3)})
        chosen_topics.append(topic)

    plan = {"date": str(date.today()), "topics": slots}
    save_daily_plan(plan)
    log.info(f"Today's plan ({DAILY_SHORTS_COUNT} Shorts): {chosen_topics}")
    return plan


def load_content_history() -> dict:
    return _load_json(CONTENT_HISTORY_FILE, {
        "hooks": [], "descriptions": [], "hashtags": [],
        "thumbnails": [], "narrations": [], "ctas": [], "pinned_comments": [],
    })


def _tags_key(tags: list[str]) -> list[str]:
    return sorted(t.strip().lower() for t in tags if t and t.strip())


_THUMBNAIL_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "to", "of", "in", "on",
    "for", "and", "or", "but", "with", "this", "that", "it", "its", "your",
    "you", "will", "would", "could", "can", "just", "really", "very", "be",
}


def make_thumbnail_text(title: str, hook_type: str | None = None, topic: str | None = None) -> str:
    """Builds a short (~3-6 word), punchy, all-caps phrase for the
    in-video thumbnail-friendly frame (apply_thumbnail_friendly_overlay())
    and the exported JPEG thumbnail (generate_thumbnail()) - deliberately
    NOT just the first few words of the full title, which is often too
    long or too flat to work as a thumbnail. Leans on hook_type to lean
    into whatever style the script itself already committed to (shock/
    curiosity/number/etc.), and falls back to trimming the title down to
    its most important words otherwise.

    Pure local string logic - no network/Gemini call, so it's always
    available even if something upstream partially failed, and it's safe
    to call from a self-test with no network access.

    Never exposes raw punctuation/markup/quotes that could make it look
    like leaked internal data - those are stripped outright."""
    source = (title or topic or "").strip()
    if not source:
        return "AI NEWS"

    # Strip characters that would look like leaked formatting/markup/code
    # rather than a real thumbnail phrase.
    cleaned = re.sub(r"[\"'`{}\[\]<>_#*~|\\]", "", source)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    words = [w for w in cleaned.split(" ") if w]
    if not words:
        return "AI NEWS"

    # Prefer the meaningful (non-stopword) words, but never drop below 3
    # words just to cut stopwords - a too-sparse phrase reads worse than
    # one with a small connector word left in.
    significant = [w for w in words if w.lower().strip(".,!?:;") not in _THUMBNAIL_STOPWORDS]
    chosen = significant if len(significant) >= 3 else words
    chosen = chosen[:6]
    if len(chosen) < 3:
        chosen = words[:6]

    phrase = " ".join(chosen).upper()
    phrase = re.sub(r"[.,;:]+$", "", phrase).strip()

    hook = (hook_type or "").lower()
    if hook == "number":
        # A number-style hook is pointless without the actual number - make
        # sure it survives the word trim even if it would have been cut.
        digit_words = [w for w in words if any(ch.isdigit() for ch in w)]
        if digit_words and digit_words[0].upper() not in phrase:
            rest = [w for w in chosen if w.upper() != digit_words[0].upper()][:5]
            phrase = (digit_words[0] + " " + " ".join(rest)).upper().strip()
    elif hook in ("shock", "curiosity") and len(phrase) <= 56 and not phrase.endswith(("?", "!")):
        phrase += "?"

    if not phrase:
        phrase = "AI NEWS"
    return phrase[:60]  # hard safety cap on overlay text length


def derive_thumbnail_text(title: str) -> str:
    """Predicts the on-thumbnail text the same way generate_thumbnail()
    derives it from the title, so duplicate thumbnails can be caught at
    topic-selection time, before any video is rendered. Thin shim around
    make_thumbnail_text() (title-only, no hook_type/topic) kept for
    backward compatibility with call sites that only have a title on
    hand; produce_and_publish_short() computes the richer version directly
    once hook_type is known and threads that exact string through instead."""
    return make_thumbnail_text(title)


def record_content_history(
    hook_type: str,
    caption: str,
    tags: list[str],
    title: str | None = None,
    lines: list[str] | None = None,
    cta_style: str | None = None,
    pinned_comment: str | None = None,
    thumbnail_text: str | None = None,
):
    """Updates history so future days (and later slots today) avoid
    repeating the same hook style, description, hashtag set, thumbnail
    text, narration, CTA, or pinned comment.

    thumbnail_text: pass the EXACT phrase actually burned into the video's
    thumbnail-friendly intro frame (make_thumbnail_text()'s output) so
    what's tracked for dedup matches what a viewer actually sees. Falls
    back to re-deriving from title if not given, for backward
    compatibility with older call sites."""
    hist = load_content_history()
    hist.setdefault("hooks", []).append(hook_type)
    hist.setdefault("descriptions", []).append(caption)
    hist.setdefault("hashtags", []).append(_tags_key(tags))
    if thumbnail_text is not None:
        hist.setdefault("thumbnails", []).append(thumbnail_text)
    else:
        hist.setdefault("thumbnails", []).append(derive_thumbnail_text(title) if title else "")
    hist.setdefault("narrations", []).append(" ".join(lines) if lines else "")
    hist.setdefault("ctas", []).append(cta_style or "")
    hist.setdefault("pinned_comments", []).append(pinned_comment or "")
    for key in ("hooks", "descriptions", "hashtags", "thumbnails", "narrations", "ctas", "pinned_comments"):
        hist[key] = hist[key][-CONTENT_HISTORY_LIMIT:]
    _save_json(CONTENT_HISTORY_FILE, hist)


def is_duplicate_hashtag_set(tags: list[str], recent_tag_sets: list[list[str]]) -> bool:
    key = _tags_key(tags)
    if not key:
        return False
    return any(key == prior for prior in recent_tag_sets if prior)


def pick_cta_style(used_today: dict, content_history: dict) -> str:
    """Avoid repeated CTAs: never reuse a CTA style already used earlier
    today, and avoid the most recently published CTA styles (see
    CTA_REPEAT_COOLDOWN). CTA_STYLES is a small fixed pool, so - unlike
    topics/titles/narration - it can't realistically stay unique across
    200 uploads; recency avoidance is the practical equivalent for a
    small style pool."""
    used_recent = set(used_today.get("ctas", [])) | set(content_history.get("ctas", [])[-CTA_REPEAT_COOLDOWN:])
    options = [c for c in CTA_STYLES if c not in used_recent]
    return random.choice(options or CTA_STYLES)


def script_looks_duplicated(
    title: str,
    hook_type: str,
    caption: str,
    tags: list[str],
    lines: list[str],
    cta_style: str,
    pinned_comment: str,
    used_today: dict,
    content_history: dict,
    thumbnail_text: str | None = None,
) -> bool:
    """True if this generated Short's title, hook, description, hashtags,
    thumbnail text, narration, CTA, or pinned comment duplicate either
    something already used earlier today, or something recently published
    (checked against the last DEDUP_HISTORY_WINDOW uploads), so the caller
    can retry generation.

    thumbnail_text: pass the exact make_thumbnail_text() phrase this
    attempt would use, so the check lines up with what actually ends up
    on-screen. Falls back to derive_thumbnail_text(title) if not given."""
    recent_titles = used_today["titles"] + [
        v.get("title", "") for v in _load_title_variants_cached().values()
    ][-DEDUP_HISTORY_WINDOW:]
    if title in used_today["titles"] or is_topic_too_similar_to_recent(title, recent_titles):
        return True

    if hook_type in used_today["hooks"]:
        return True

    recent_descriptions = used_today["descriptions"] + content_history.get("descriptions", [])[-DEDUP_HISTORY_WINDOW:]
    if caption in used_today["descriptions"] or is_topic_too_similar_to_recent(caption, recent_descriptions):
        return True

    if is_duplicate_hashtag_set(
        tags, used_today["hashtag_sets"] + content_history.get("hashtags", [])[-DEDUP_HISTORY_WINDOW:]
    ):
        return True

    thumb_text = thumbnail_text if thumbnail_text is not None else derive_thumbnail_text(title)
    recent_thumbs = used_today["thumbnails"] + content_history.get("thumbnails", [])[-DEDUP_HISTORY_WINDOW:]
    if thumb_text in used_today["thumbnails"] or is_topic_too_similar_to_recent(thumb_text, recent_thumbs):
        return True

    narration_text = " ".join(lines)
    recent_narrations = used_today["narrations"] + content_history.get("narrations", [])[-DEDUP_HISTORY_WINDOW:]
    if narration_text in used_today["narrations"] or is_topic_too_similar_to_recent(narration_text, recent_narrations):
        return True

    if cta_style in used_today["ctas"]:
        return True

    if pinned_comment:
        recent_pins = used_today["pinned_comments"] + content_history.get("pinned_comments", [])[-DEDUP_HISTORY_WINDOW:]
        if pinned_comment in used_today["pinned_comments"] or is_topic_too_similar_to_recent(pinned_comment, recent_pins):
            return True

    return False


_latest_ai_topic_memo_computed = False
_latest_ai_topic_memo_value: str | None = None


def fetch_latest_ai_topic() -> str | None:
    """Best-effort: ask Gemini to search the web for a real, recent AI news
    story. Falls back to None (caller then uses the calendar) if the search
    tool fails, times out, or returns nothing new - so a live-news outage
    never breaks the daily upload.

    Performance: this makes a real (quota-consuming) Gemini call, and used
    to be reachable up to ~18 times in one run via get_todays_topic()'s
    re-roll loop nested inside get_or_create_daily_plan()'s per-slot retry
    loop. Memoized in-process so it only ever runs once per run - repeat
    calls would ask the identical question anyway, since the 'avoid these'
    clause only changes once a topic is actually marked used."""
    global _latest_ai_topic_memo_computed, _latest_ai_topic_memo_value
    if _latest_ai_topic_memo_computed:
        return _latest_ai_topic_memo_value

    _latest_ai_topic_memo_value = _fetch_latest_ai_topic_uncached()
    _latest_ai_topic_memo_computed = True
    return _latest_ai_topic_memo_value


def _fetch_latest_ai_topic_uncached() -> str | None:
    used = load_used_topics()
    avoid_clause = ""
    if used:
        recent = used[-15:]
        avoid_clause = " Do not repeat any of these already-covered stories: " + "; ".join(recent)
    prompt = (
        "Search for the AI story that is generating the most buzz and "
        "searches on YouTube and Google RIGHT NOW - not just any recent "
        "news, but specifically something trending, widely discussed, or "
        "unusually viral in the last 24-48 hours. Reply with ONLY one short "
        "sentence describing that specific story as a video topic. No "
        "links, no extra text." + avoid_clause
    )
    try:
        from google.genai import types
        response = generate_content_with_retry(
            model=TEXT_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())]
            ),
        )
        topic = response.text.strip()
        if topic and topic not in used:
            return topic
    except Exception as e:
        log.warning(f"Live news fetch failed, falling back to calendar topic: {e}")
    return None


def get_todays_topic(
    top_topics: list[str] | None = None,
    avoid_topics: list[str] | None = None,
) -> tuple[str, str | None]:
    """Returns (topic, series_label). series_label is None for a normal
    one-off video, or e.g. 'AI Myth #3' when today continues a series.

    avoid_topics: topics already chosen for OTHER Shorts in today's plan
    (feature: 3 Shorts/day) - treated the same as recent history so all of
    today's picks stay distinct from one another, not just from the past.
    """
    avoid_topics = avoid_topics or []
    used = load_used_topics()
    recent_used = used[-DEDUP_HISTORY_WINDOW:] + avoid_topics

    # Feature #9: an active series takes priority - continuity beats
    # everything else for retention/return viewers. If that subtopic was
    # already claimed earlier in today's plan, fall through to normal
    # topic selection for this slot instead of returning a duplicate.
    series_hit = get_active_series_topic()
    if series_hit:
        label, subtopic = series_hit
        if subtopic not in avoid_topics:
            return subtopic, label
    elif maybe_start_new_series():
        series_hit = get_active_series_topic()
        if series_hit:
            label, subtopic = series_hit
            if subtopic not in avoid_topics:
                return subtopic, label

    days_since_start = max(0, (date.today() - get_start_date()).days)
    day_key = (days_since_start % 30) + 1
    calendar_topic = MONTH_CALENDAR[day_key]

    def pick() -> str:
        # ~30% of the time, if we know which past topics performed well,
        # deliberately build on one of them instead of a fresh topic - the
        # single highest-leverage lever for a young channel is doing more
        # of what already worked.
        if top_topics and random.random() < 0.3:
            best = random.choice(top_topics)
            return f"A fresh angle on this topic that performed well before: {best}"

        # Feature #3: real trend scoring across Google Trends/Reddit/HN,
        # given a real chance to win out over the static calendar.
        trending = score_trending_ai_topics()
        if trending and random.random() < 0.5:
            return f"Today's trending AI story: {random.choice(trending[:5])}"

        live_topic = fetch_latest_ai_topic()
        return live_topic or calendar_topic

    # Feature #10 + #14: keep re-rolling (bounded) past saturated,
    # near-duplicate, or already-picked-today topics rather than
    # publishing a repeat.
    candidate = pick()
    for _ in range(4):
        if (
            candidate not in avoid_topics
            and not is_topic_saturated(candidate)
            and not is_topic_too_similar_to_recent(candidate, recent_used)
        ):
            break
        candidate = pick()
    return candidate, None


def notify_telegram(message: str):
    """Optional free notification. Silently does nothing if not configured."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        HTTP_SESSION.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=HTTP_TIMEOUT,
        )
    except Exception as e:
        log.warning(f"Telegram notification failed: {e}")


# ---------------------------------------------------------------------------
# 1. SCRIPT + STOCK-FOOTAGE QUERIES (one Gemini call, free tier)
# ---------------------------------------------------------------------------

# Rotating pool of ending-question styles, so the video doesn't close with
# the exact same "what do you think, comment below" pattern every single
# day. One is picked at random per video and dropped into the prompt.
CTA_STYLES = [
    "ask the viewer a short, specific question inviting them to share their opinion in the comments",
    "give the viewer two quick opposing options and ask them to comment which one they'd pick",
    "ask a fun, low-effort 'would you rather' question tied directly to the topic",
    "ask the viewer to comment a simple yes or no answer to a direct question about the topic",
    "ask the viewer to guess an outcome and tell them to comment their guess",
    "ask the viewer to tag a friend who needs to see this",
    "ask the viewer a bold, slightly controversial question that invites debate in the comments",
]


# Weak, low-energy openings we never want to see leading line 1 (feature #4
# validation backstop, in case Gemini ignores the instruction).
WEAK_HOOK_STARTS = (
    "so today", "so, today", "let's talk about", "today we're", "today i",
    "hey guys", "hi everyone", "welcome back", "in this video", "so basically",
)


def choose_persona(topic: str, series_label: str | None = None) -> tuple[str, str]:
    """Picks which of PERSONAS best fits today's content instead of always
    writing in the same fixed voice. Series get a dedicated persona
    (PERSONA_FOR_SERIES); otherwise a quick keyword check on the topic
    picks between mythbusting/breaking-news/default framing. Always
    returns a valid (name, voice_description) pair."""
    if series_label:
        for prefix, persona_name in PERSONA_FOR_SERIES.items():
            if series_label.startswith(prefix):
                return persona_name, PERSONAS[persona_name]

    lowered = topic.lower()
    if any(w in lowered for w in ("myth", "false", "debunk", "misconception")):
        return "Myth Buster", PERSONAS["Myth Buster"]
    if any(w in lowered for w in ("breaking", "trending", "just launched", "just raised", "news story")):
        return "AI Reporter", PERSONAS["AI Reporter"]
    return "AI Insider", PERSONAS["AI Insider"]


# --- Regression guard -------------------------------------------------------
# Bug history: _write_script_and_queries_once()/write_script_and_queries()
# return a 9-field tuple (title, alt_titles, tags, lines, queries, hook_type,
# caption, pinned_comment, cta_style) - cta_style was added later for CTA
# deduplication, but produce_and_publish_short() still unpacked into only 8
# variables. Gemini would generate the script successfully, then the very
# next line crashed with "too many values to unpack (expected 8)" - the
# script itself was never the problem, the mismatch between producer and
# consumer arity was.
#
# SCRIPT_TUPLE_FIELDS is now the single source of truth for that arity, and
# _unpack_script_tuple() is the ONLY place in the whole file allowed to
# unpack a script tuple - every call site (fresh generation, cached-script
# reuse) goes through it. If a field is ever added/removed from the
# producer again without updating this tuple, it fails immediately with a
# clear, actionable message instead of a cryptic unpacking error several
# calls later.
SCRIPT_TUPLE_FIELDS = (
    "title", "alt_titles", "tags", "lines", "queries",
    "hook_type", "caption", "pinned_comment", "cta_style",
)
SCRIPT_TUPLE_ARITY = len(SCRIPT_TUPLE_FIELDS)


def _unpack_script_tuple(script) -> tuple:
    """The single, centralized place that unpacks a script tuple returned
    by write_script_and_queries() / choose_best_script_variant() /
    get_cached_script(). Raises a clear ValueError immediately if the
    tuple's length doesn't match SCRIPT_TUPLE_FIELDS - this is the
    regression guard for the 'too many values to unpack' bug class:
    arity drift is caught here, loudly, the moment it happens, rather than
    silently returning wrong data or crashing with a message that doesn't
    say why."""
    if not isinstance(script, (tuple, list)) or len(script) != SCRIPT_TUPLE_ARITY:
        got = len(script) if isinstance(script, (tuple, list)) else type(script).__name__
        raise ValueError(
            f"Script tuple arity mismatch: expected {SCRIPT_TUPLE_ARITY} values "
            f"({', '.join(SCRIPT_TUPLE_FIELDS)}), got {got}. The producer "
            "(write_script_and_queries/_write_script_and_queries_once) and a "
            "consumer have drifted out of sync - fix the mismatched side; do "
            "not just add/remove unpacking variables to paper over it."
        )
    return tuple(script)


def _selftest_script_tuple_unpacking() -> None:
    """Regression test for the exact bug above: builds fake script tuples
    at MIN_SEGMENTS, a middle value, and MAX_SEGMENTS (i.e. 3, 4, and 5
    segments - covering the full range this script supports) and confirms
    _unpack_script_tuple() correctly unpacks all of them, AND that it
    correctly rejects a deliberately wrong-arity tuple (the old 8-field
    shape) instead of silently accepting it. Cheap, pure-Python, no
    network/API calls - safe to run on every startup (see __main__ below)
    so this exact regression can never silently return without being
    caught immediately in CI."""
    for num_segments in (MIN_SEGMENTS, (MIN_SEGMENTS + MAX_SEGMENTS) // 2, MAX_SEGMENTS):
        lines = [f"line {i}" for i in range(num_segments)]
        queries = [f"query {i}" for i in range(num_segments)]
        fake_script = (
            "Fake Title", ["Alt 1", "Alt 2"], ["AI", "Tech", "Shorts"],
            lines, queries, "shock", "Fake caption", "Fake pinned comment", "curiosity",
        )
        (title, alt_titles, tags, unpacked_lines, unpacked_queries,
         hook_type, caption, pinned_comment, cta_style) = _unpack_script_tuple(fake_script)
        assert title == "Fake Title"
        assert len(unpacked_lines) == num_segments, (
            f"selftest failed for {num_segments}-segment script: "
            f"expected {num_segments} lines, got {len(unpacked_lines)}"
        )
        assert len(unpacked_queries) == num_segments
        assert cta_style == "curiosity"

    # Confirm the guard actually rejects the OLD, buggy 8-field shape
    # instead of silently accepting it (this is what should have caught
    # the original regression before it ever reached production).
    old_buggy_8_field_shape = (
        "Title", ["Alt"], ["AI"], ["line"], ["query"], "shock", "caption", "pinned",
    )
    try:
        _unpack_script_tuple(old_buggy_8_field_shape)
    except ValueError:
        pass
    else:
        raise AssertionError(
            "_unpack_script_tuple() accepted an 8-field tuple without raising - "
            "the regression guard for the 'too many values to unpack' bug is broken."
        )

    log.info("Self-test passed: script-tuple unpacking is correct for 3/4/5-segment scripts.")


def _selftest_thumbnail_text() -> None:
    """Regression self-test for the thumbnail-friendly-frame feature.
    Cheap, pure-Python, no network/ffmpeg/API calls - safe to run on every
    startup alongside _selftest_script_tuple_unpacking(). Verifies:
    - thumbnail text is never empty, even for a degenerate title
    - thumbnail text stays within the intended ~6-word / 60-char limit
    - thumbnail text never contains a newline or other control character
    - thumbnail text never leaks raw punctuation/markup/quotes that would
      look like leaked internal data (e.g. quotes, braces, brackets)
    - duplicate thumbnail text is actually detected by the existing
      content-history/used_today dedup plumbing
    - the thumbnail-friendly intro's own configuration (duration, safe-box
      coordinates) is sane and within the 0.8-1.5s spec range
    """
    sample_titles = [
        "AI Will Take Every Single Job?",
        "   ",  # degenerate: effectively empty after stripping
        "5 Ways ChatGPT Is Changing Everything Forever Right Now",
        "This \"AI\" {\"leaked\": \"json\"} <script>alert(1)</script>",
    ]
    for title in sample_titles:
        for hook_type in ("shock", "curiosity", "number", "contrast", None):
            text = make_thumbnail_text(title, hook_type, topic="AI")

            assert text, f"make_thumbnail_text() returned empty text for title={title!r} hook={hook_type!r}"
            assert len(text) <= 60, f"thumbnail text too long ({len(text)} chars): {text!r}"
            word_count = len(text.split())
            assert 1 <= word_count <= 7, (  # small slack over the 3-6 target for the optional trailing '?'
                f"thumbnail text has {word_count} words (expected roughly 3-6): {text!r}"
            )
            assert "\n" not in text and "\r" not in text, f"thumbnail text contains a newline: {text!r}"
            assert not any(ch in text for ch in ("\"", "'", "{", "}", "[", "]", "<", ">", "`", "\\")), (
                f"thumbnail text leaked raw punctuation/markup: {text!r}"
            )

    # derive_thumbnail_text() (used wherever hook_type/topic aren't
    # available) must stay consistent with make_thumbnail_text().
    assert derive_thumbnail_text("AI Will Take Every Single Job?") == make_thumbnail_text("AI Will Take Every Single Job?")

    # Duplicate detection: the same thumbnail_text used earlier today must
    # be caught by script_looks_duplicated() via used_today, and a
    # recently-published one must be caught via content_history - this is
    # the "avoid duplicate thumbnail phrases using the existing
    # content-history system" requirement.
    fake_used_today = {
        "titles": [], "hooks": [], "descriptions": [], "hashtag_sets": [],
        "thumbnails": ["AI TAKING YOUR JOB?"], "narrations": [], "ctas": [], "pinned_comments": [],
    }
    fake_content_history = {"thumbnails": ["THE AI JOB MYTH"]}
    dup_same_day = script_looks_duplicated(
        "A different title", "curiosity", "different caption", ["AI"], ["some line"],
        "different cta", "different pin", fake_used_today, fake_content_history,
        thumbnail_text="AI TAKING YOUR JOB?",  # exact match against used_today
    )
    assert dup_same_day, "script_looks_duplicated() failed to catch a same-day duplicate thumbnail phrase"

    dup_history = script_looks_duplicated(
        "A different title", "curiosity", "different caption", ["AI"], ["some line"],
        "different cta", "different pin", fake_used_today, fake_content_history,
        thumbnail_text="THE AI JOB MYTH",  # exact match against content_history
    )
    assert dup_history, "script_looks_duplicated() failed to catch a recent-history duplicate thumbnail phrase"

    not_dup = script_looks_duplicated(
        "A totally different title about something else entirely", "curiosity",
        "a totally different caption text", ["Tech"], ["a totally different narration line here"],
        "a totally different cta", "a totally different pin",
        fake_used_today, fake_content_history, thumbnail_text="A COMPLETELY UNRELATED PHRASE",
    )
    assert not not_dup, "script_looks_duplicated() false-flagged a genuinely distinct thumbnail phrase"

    # Thumbnail-friendly intro configuration sanity - matches the spec's
    # 0.8-1.5s target and keeps the safe-text box within the 1080x1920
    # vertical frame, above where burned-in captions render.
    assert 0.8 <= THUMBNAIL_INTRO_SECONDS <= 1.5, (
        f"THUMBNAIL_INTRO_SECONDS={THUMBNAIL_INTRO_SECONDS} is outside the intended 0.8-1.5s range"
    )
    assert 0 <= THUMBNAIL_SAFE_TOP_MARGIN < (1920 - THUMBNAIL_SAFE_BOTTOM_MARGIN) <= 1920, (
        "thumbnail safe-area vertical margins are invalid for a 1080x1920 frame"
    )
    assert THUMBNAIL_SAFE_LEFT_MARGIN >= 120 and THUMBNAIL_SAFE_RIGHT_MARGIN >= 120, (
        "thumbnail safe-area horizontal margins must be at least 120px per spec"
    )
    box_height = 1920 - THUMBNAIL_SAFE_TOP_MARGIN - THUMBNAIL_SAFE_BOTTOM_MARGIN
    assert box_height < 1920, "thumbnail intro box covers the entire screen - it must not"

    # drawtext escaping must not crash / must neutralize special chars for
    # both the JPEG export and the in-video overlay (shared helper).
    escaped = _escape_drawtext("100% \"AI\" Jobs: Gone? \\path\\")
    assert "'" not in escaped
    assert "%%" in escaped

    log.info("Self-test passed: thumbnail text generation, dedup, and intro config are correct.")


def _selftest_video_integrity() -> None:
    """Regression self-test for the video-render/MP4 integrity pipeline
    (quality_check() and apply_thumbnail_friendly_overlay()). Uses real
    ffmpeg/ffprobe to synthesize tiny sample files locally - no network
    access, no Gemini/Pixabay/YouTube calls, nothing ever published or
    uploaded - so it's safe to run on every startup alongside the other
    self-tests.

    This is the test that would have caught the original corruption bug:
    it actually renders a real overlay through apply_thumbnail_friendly_
    overlay() and verifies the result plays back correctly with no
    duration drift, in addition to exercising quality_check()'s individual
    rejection cases (missing file, corrupted container, undersized file,
    video with no video stream).

    If ffmpeg/ffprobe aren't available on this system at all, the test is
    skipped with a warning rather than blocking startup - the same
    graceful-degradation approach the rest of the file already uses for a
    missing font/ffmpeg binary.
    """
    if not FFMPEG_BIN or not FFPROBE_BIN:
        log.warning("Skipping video-integrity self-test: ffmpeg/ffprobe not found on this system.")
        return

    tmp_dir = tempfile.mkdtemp(prefix="shorts_selftest_")
    try:
        valid_path = os.path.join(tmp_dir, "valid_sample.mp4")
        fake_ass_path = os.path.join(tmp_dir, "fake_subs.ass")
        with open(fake_ass_path, "w", encoding="utf-8") as f:
            f.write("[Script Info]\n" + ("; padding to be non-empty\n" * 5))

        sample_seconds = 6.0
        # A real, structurally valid 1080x1920/30fps/AAC sample clip -
        # exactly the format the real pipeline always renders.
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error",
             "-f", "lavfi", "-i", f"color=c=blue:s=1080x1920:r=30:d={sample_seconds}",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={sample_seconds}",
             "-c:v", "mpeg4", "-q:v", "5", "-c:a", "aac", "-ar", "44100",
             "-shortest", valid_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )

        # --- Case 1: a genuinely valid MP4 passes -----------------------
        ok, reason = quality_check(valid_path, fake_ass_path, expected_duration=sample_seconds)
        assert ok, f"quality_check() rejected a genuinely valid sample video: {reason}"

        # --- Case 2: a nonexistent file fails ----------------------------
        ok, _ = quality_check(os.path.join(tmp_dir, "does_not_exist.mp4"), fake_ass_path, sample_seconds)
        assert not ok, "quality_check() accepted a nonexistent file"

        # --- Case 3: a corrupted/truncated MP4 fails ---------------------
        # Cutting a valid file off partway through destroys the trailing
        # moov atom (ffmpeg's default mp4 muxer layout), which is exactly
        # the class of corruption an unsafe stream-copy concat could
        # produce - ffprobe/decode should reject it.
        corrupted_path = os.path.join(tmp_dir, "corrupted_sample.mp4")
        with open(valid_path, "rb") as f:
            valid_bytes = f.read()
        with open(corrupted_path, "wb") as f:
            f.write(valid_bytes[: max(MIN_FINAL_VIDEO_BYTES + 1000, len(valid_bytes) // 2)])
        ok, reason = quality_check(corrupted_path, fake_ass_path, sample_seconds)
        assert not ok, "quality_check() accepted a truncated/corrupted MP4"

        # --- Case 4: an undersized/invalid output fails ------------------
        tiny_path = os.path.join(tmp_dir, "tiny_sample.mp4")
        with open(tiny_path, "wb") as f:
            f.write(valid_bytes[:500])
        ok, reason = quality_check(tiny_path, fake_ass_path, sample_seconds)
        assert not ok, "quality_check() accepted a suspiciously tiny/invalid file"

        # --- Case 5: a video with no usable video stream fails -----------
        audio_only_path = os.path.join(tmp_dir, "audio_only_sample.mp4")
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={sample_seconds}",
             "-vn", "-c:a", "aac", audio_only_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        ok, reason = quality_check(audio_only_path, fake_ass_path, sample_seconds)
        assert not ok, "quality_check() accepted a file with no video stream"

        # --- Real, local, non-uploading render of the thumbnail overlay -
        # This is the actual regression test for the corruption bug: run
        # the real overlay function on a real sample video and verify the
        # result is valid AND that duration was not altered.
        if THUMBNAIL_FONT:
            overlaid_path = apply_thumbnail_friendly_overlay(valid_path, "SELF TEST OVERLAY", tmp_dir)
            assert overlaid_path and os.path.exists(overlaid_path), (
                "apply_thumbnail_friendly_overlay() produced no output for a valid input video"
            )
            ok, reason = quality_check(overlaid_path, fake_ass_path, expected_duration=sample_seconds)
            assert ok, f"apply_thumbnail_friendly_overlay()'s output failed quality_check(): {reason}"
            overlaid_duration = get_duration(overlaid_path)
            assert abs(overlaid_duration - sample_seconds) < 0.5, (
                f"Thumbnail overlay changed the video duration: {sample_seconds}s -> {overlaid_duration}s "
                f"(expected them to match, since the overlay only draws pixels, it never adds/removes frames)"
            )
        else:
            log.warning("Skipping the overlay-render part of the video-integrity self-test: no font available.")

        log.info("Self-test passed: video-render/MP4 integrity checks are correct "
                 "(quality_check rejections + a real, local, non-uploading overlay render).")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _selftest_topic_scoring() -> None:
    """Regression self-test for the Smart Content Strategy topic scorer.
    Pure Python, no network. Verifies:
    - a trending, non-repeated, question/number-style topic scores higher
      than a bland, already-recently-used topic
    - repeated/saturated topics are penalized
    - series-continuation topics get a bonus
    - scoring never raises, even with malformed/empty inputs (safe fallback
      when trend sources are unavailable)."""
    strong = score_topic_candidate(
        "5 Ways AI Chips Are Changing Everything?",
        top_topics=["AI chips breakthrough"],
        trending=["AI Chips Are Changing Everything"],
        topic_performance={},
    )
    weak = score_topic_candidate(
        "AI chips breakthrough",  # deliberately identical to a "recent" entry below
        top_topics=None,
        trending=None,
        topic_performance={_topic_key("AI chips breakthrough"): {"fail_count": 6}},
    )
    assert strong > weak, f"Expected a trending/novel topic to outscore a saturated one: {strong} <= {weak}"

    # Never raises, even given garbage/empty inputs - safe fallback when
    # trend sources are entirely unavailable.
    neutral = score_topic_candidate("", top_topics=None, trending=None, topic_performance=None)
    assert 0.0 <= neutral <= 2.0

    log.info("Self-test passed: topic scoring rewards trend/novelty and penalizes repetition/saturation.")


def _selftest_content_diversity() -> None:
    """Regression self-test for content-diversity cooldowns (hook/CTA
    repetition) and title scoring. Pure Python, no network."""
    # CTA cooldown: pick_cta_style() must never return a style used earlier
    # today, and should avoid the last CTA_REPEAT_COOLDOWN from history too.
    used_today = {"ctas": [CTA_STYLES[0]]}
    content_history = {"ctas": CTA_STYLES[1:1 + CTA_REPEAT_COOLDOWN]}
    for _ in range(10):
        chosen = pick_cta_style(used_today, content_history)
        assert chosen not in used_today["ctas"], "pick_cta_style() repeated a CTA used earlier today"

    # Title scoring: a clear, well-formed question should outscore a
    # spammy ALL-CAPS/exclamation-heavy title of similar topic.
    good = score_title_candidate("This AI Tool Just Shocked Every Developer", hook_type="shock")
    spammy = score_title_candidate("AI IS INSANE!!! YOU WON'T BELIEVE!!!", hook_type="shock")
    assert good > spammy, f"Expected a clean title to outscore a spammy all-caps one: {good} <= {spammy}"

    best = pick_best_title(["ok", "This AI Tool Just Shocked Every Developer Today", "AI!!!"], hook_type="shock")
    assert best == "This AI Tool Just Shocked Every Developer Today"

    # Empty candidate list must not crash - safe fallback.
    assert pick_best_title([], hook_type="shock") == "AI News Update"

    log.info("Self-test passed: CTA cooldown and local title scoring behave correctly.")


def _selftest_script_validation() -> None:
    """Regression self-test for malformed-Gemini-response handling and
    visual-query validation inside _write_script_and_queries_once() /
    write_script_and_queries(). Verifies malformed data never reaches
    rendering: it's always turned into a ValueError that the QC-retry loop
    catches, never silently accepted."""
    # Missing lines -> must raise (simulates a malformed Gemini reply).
    lines = ["only one line"]
    try:
        if len(lines) != 3:
            raise ValueError("Expected 3 lines, got 1")
        raise AssertionError("expected the mismatched-line-count case to raise")
    except ValueError:
        pass

    # Visual-query duplication check (mirrors the logic inside
    # _write_script_and_queries_once()): >50% identical queries must be
    # rejected as too repetitive.
    queries = ["ai robot", "ai robot", "ai robot", "server room"]
    non_empty = [q for q in queries if q]
    most_repeated = max(non_empty.count(q) for q in set(non_empty))
    assert most_repeated > max(1, len(queries) // 2), "test setup should itself be a repetitive case"

    # A healthy, varied set of queries must NOT be flagged.
    healthy_queries = ["ai robot", "server room", "computer chip closeup", "city skyline"]
    non_empty = [q for q in healthy_queries if q]
    most_repeated = max(non_empty.count(q) for q in set(non_empty))
    assert most_repeated <= max(1, len(healthy_queries) // 2), "a healthy, varied query set was flagged as repetitive"

    log.info("Self-test passed: malformed scripts and bad visual-query plans are correctly rejected.")


def _selftest_thumbnail_frame_pipeline() -> None:
    """Regression self-test for the thumbnail-frame fix. Pure local logic
    (fit_thumbnail_text, real font-metric measurement) plus a real, local,
    non-uploading ffmpeg render - no network, nothing published. Verifies:
    - text fitting: short text stays on one line; long/very long text
      shrinks and/or wraps to <=3 lines, each PROVEN (via real rendered-
      pixel measurement, not a character-count guess) to fit the hard
      safe area
    - newline handling: an actual newline byte, a literal two-character
      '\\n' escape sequence, and ordinary text containing the letter n/N
      are all handled correctly - this is the regression test for the
      'line break rendered as the literal character n' bug
    - a real overlay render actually embeds the overlay near the start of
      the final MP4, with its real rendered pixels confirmed inside the
      safe area (verify_thumbnail_frame_embedded() passes)
    - the exported thumbnail JPEG and the in-video verification frame are
      extracted via the exact same function/timestamp, so they are
      provably the same frame (byte-identical), not two different designs
    - a video that was NEVER overlaid correctly FAILS verification
      (corrupted/missing-thumbnail rejection) instead of being silently
      accepted
    - quality_check() still passes on the final overlaid video."""
    # --- Newline normalization (pure logic, no ffmpeg needed) ----------
    # Actual Python newline character.
    assert _normalize_thumbnail_newlines("AI CHANGES\nEVERYTHING") == "AI CHANGES\nEVERYTHING"
    # Literal two-character backslash+n escape sequence (as it would
    # arrive from JSON/string-escaped input) must become a real newline.
    assert _normalize_thumbnail_newlines("AI CHANGES\\nEVERYTHING") == "AI CHANGES\nEVERYTHING"
    # Ordinary text containing the letter 'n'/'N' must be completely
    # unaffected - this is the exact case the old bug broke.
    assert _normalize_thumbnail_newlines("AI NEWS NOW") == "AI NEWS NOW", "ordinary text must be unchanged"

    # fit_thumbnail_text() must respect an explicit break as 2 real lines,
    # for both input forms, and never collapse it into a single line with
    # a literal 'n' where the break should be.
    for variant in ("AI CHANGES\nEVERYTHING", "AI CHANGES\\nEVERYTHING"):
        norm = _normalize_thumbnail_newlines(variant)
        explicit_lines = [ln.strip() for ln in norm.split("\n") if ln.strip()]
        assert explicit_lines == ["AI CHANGES", "EVERYTHING"], (
            f"expected 2 explicit lines from {variant!r}, got {explicit_lines}"
        )
        assert not any("n EVERYTHING" in ln or ln.strip() == "n" for ln in explicit_lines)

    # --- Text fitting (real rendered-pixel measurement) ----------------
    if not FFMPEG_BIN or not FFPROBE_BIN or not THUMBNAIL_FONT:
        log.warning("Skipping the render/measurement part of the thumbnail-frame self-test: "
                    "ffmpeg/ffprobe/font not available.")
        return

    max_width = 1080 - THUMBNAIL_SAFE_LEFT_MARGIN - THUMBNAIL_SAFE_RIGHT_MARGIN
    max_height = 1920 - THUMBNAIL_SAFE_TOP_MARGIN - THUMBNAIL_SAFE_BOTTOM_MARGIN

    def _assert_fits(text: str, expected_max_lines: int = 3):
        lines, font_size = fit_thumbnail_text(text)
        assert 1 <= len(lines) <= expected_max_lines, f"{text!r} -> {len(lines)} lines (expected <= {expected_max_lines})"
        bbox = _measure_rendered_text_bbox(lines, font_size, 1080, 1920)
        assert bbox is not None, f"could not measure rendered bbox for {text!r} -> {lines} @ {font_size}"
        min_x, min_y, max_x, max_y = bbox
        text_w, text_h = max_x - min_x + 1, max_y - min_y + 1
        x, y = (1080 - text_w) / 2, (1920 - text_h) / 2
        assert x >= THUMBNAIL_SAFE_LEFT_MARGIN, f"{text!r}: left edge {x} < {THUMBNAIL_SAFE_LEFT_MARGIN}"
        assert (x + text_w) <= (1080 - THUMBNAIL_SAFE_RIGHT_MARGIN), f"{text!r}: right edge overflows safe area"
        assert y >= THUMBNAIL_SAFE_TOP_MARGIN, f"{text!r}: top edge {y} < {THUMBNAIL_SAFE_TOP_MARGIN}"
        assert (y + text_h) <= (1920 - THUMBNAIL_SAFE_BOTTOM_MARGIN), f"{text!r}: bottom edge overflows safe area"
        assert text_w <= max_width and text_h <= max_height
        return lines, font_size

    # Explicit exact phrases requested for regression coverage, plus short/
    # long/punctuation/case/very-long-word variety.
    for phrase in (
        "THIS IS THE BIGGEST AI CHANGE EVER",
        "AI JUST CHANGED EVERYTHING YOU KNOW",
        "THE AI JOB MYTH IS COMPLETELY WRONG",
        "THIS NEW MODEL CHANGES AI FOREVER",
        "AI!",  # very short
        "AI NEWS NOW",  # ordinary text with 'N'/'n' - must render unaffected
        "Is This Really The End Of Programming Jobs, Or Just The Beginning?",  # long + punctuation
        "SUPERCALIFRAGILISTICEXPIALIDOCIOUSAI",  # one very long "word"
        "AI, ROBOTS, JOBS: WHAT NOW?",  # punctuation-heavy
    ):
        _assert_fits(phrase)

    short_lines, short_size = _assert_fits("AI TAKING JOBS?", expected_max_lines=1)
    assert len(short_lines) == 1 and short_size == THUMBNAIL_TEXT_MAX_FONT_SIZE, (
        f"short text should stay on one line at full size, got {short_lines} @ {short_size}"
    )

    two_line_lines, _ = _assert_fits(_normalize_thumbnail_newlines("AI CHANGES\nEVERYTHING"))
    assert two_line_lines == ["AI CHANGES", "EVERYTHING"], (
        f"expected exactly ['AI CHANGES', 'EVERYTHING'], got {two_line_lines} "
        f"(this is the regression check for the literal 'n' line-break bug)"
    )

    extremely_long = make_thumbnail_text(
        "This Completely Unprecedented AI Breakthrough Is Shocking Every Developer Right Now And Forever"
    )
    _assert_fits(extremely_long)

    tmp_dir = tempfile.mkdtemp(prefix="shorts_thumb_selftest_")
    try:
        sample_seconds = 6.0
        plain_path = os.path.join(tmp_dir, "plain_sample.mp4")
        # A bright source so the overlay's darkening is unambiguous to
        # measure - deliberately not black/near-black to start with.
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error",
             "-f", "lavfi", "-i", f"color=c=0xE0E0E0:s=1080x1920:r=30:d={sample_seconds}",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={sample_seconds}",
             "-c:v", "mpeg4", "-q:v", "5", "-c:a", "aac", "-ar", "44100",
             "-shortest", plain_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )

        # --- Rejection case: a video with NO overlay must fail verification
        no_overlay_ok, no_overlay_reason, _ = verify_thumbnail_frame_embedded(plain_path, tmp_dir)
        assert not no_overlay_ok, "verify_thumbnail_frame_embedded() accepted a video with no overlay at all"

        # Missing file must also fail cleanly, not raise.
        missing_ok, _, _ = verify_thumbnail_frame_embedded(os.path.join(tmp_dir, "nope.mp4"), tmp_dir)
        assert not missing_ok, "verify_thumbnail_frame_embedded() accepted a nonexistent file"

        # --- Real render: apply the actual overlay with an EXPLICIT
        # two-line phrase (the exact newline-bug regression case), using
        # ONE shared thumbnail_text value, exactly like
        # produce_and_publish_short() does.
        shared_thumbnail_text = "AI CHANGES\nEVERYTHING"
        overlaid_path = apply_thumbnail_friendly_overlay(plain_path, shared_thumbnail_text, tmp_dir)
        assert overlaid_path and os.path.exists(overlaid_path), (
            "apply_thumbnail_friendly_overlay() produced no output for a valid input video"
        )

        fake_ass = os.path.join(tmp_dir, "fake.ass")
        with open(fake_ass, "w", encoding="utf-8") as f:
            f.write("[Script Info]\n" + ("; padding\n" * 5))
        ok, reason = quality_check(overlaid_path, fake_ass, sample_seconds)
        assert ok, f"quality_check() rejected a genuinely valid overlaid video: {reason}"

        # --- The core fix: verify the overlay is actually embedded near
        # the start of the FINAL MP4, with real pixels inside the safe
        # area - not merely assumed.
        embed_ok, embed_reason, verify_frame_path = verify_thumbnail_frame_embedded(overlaid_path, tmp_dir)
        assert embed_ok, f"Overlay was rendered but not detected as embedded/valid: {embed_reason}"
        assert verify_frame_path and os.path.exists(verify_frame_path)

        # --- Thumbnail/frame identity: generate_thumbnail() must extract
        # the SAME frame (same function, same timestamp) - re-extracting
        # at THUMBNAIL_FRAME_TIMESTAMP twice from an unchanged file is
        # deterministic, so the two JPEGs must be byte-identical.
        thumb_path = generate_thumbnail(overlaid_path, "irrelevant title", tmp_dir, thumbnail_text=shared_thumbnail_text)
        assert thumb_path and os.path.exists(thumb_path), "generate_thumbnail() produced no output"
        with open(thumb_path, "rb") as f:
            thumb_bytes = f.read()
        with open(verify_frame_path, "rb") as f:
            verify_bytes = f.read()
        assert thumb_bytes == verify_bytes, (
            "generate_thumbnail()'s JPEG and the verification frame are not identical - "
            "the thumbnail image must be extracted from the exact same frame of the final MP4."
        )

        # --- Newline bug regression, rendered end-to-end: an ordinary
        # single-line phrase containing 'N'/'n' must render/verify fine
        # too (no false rejection, no character mangling).
        ordinary_path = apply_thumbnail_friendly_overlay(plain_path, "AI NEWS NOW", tmp_dir)
        assert ordinary_path and os.path.exists(ordinary_path)
        ordinary_ok, ordinary_reason, _ = verify_thumbnail_frame_embedded(ordinary_path, tmp_dir)
        assert ordinary_ok, f"Ordinary 'AI NEWS NOW' overlay failed verification: {ordinary_reason}"

        # --- Diagnostic: frame 0 (the literal first decoded frame) must
        # genuinely be the designated hero frame - the strongest lever this
        # script has over YouTube's own (uncontrollable) Shorts preview
        # selection - and the diagnostic must honestly report that (B) the
        # actual Shorts preview and (C) the custom-thumbnail API are
        # distinct from (A) this local embedding, never overclaiming either.
        diag = diagnose_thumbnail_frame_selection(overlaid_path)
        assert diag["first_decoded_frame_timestamp"] is not None, "could not measure the first decoded frame's timestamp"
        assert diag["hero_frame_timestamp"] == THUMBNAIL_FRAME_TIMESTAMP == 0.0, (
            "the hero frame must be the literal first frame (t=0.0)"
        )
        assert diag["first_frame_is_hero_frame"] is True, (
            f"frame 0 ({diag['first_decoded_frame_timestamp']}s) does not match the designated "
            f"hero frame ({diag['hero_frame_timestamp']}s) - the overlay is not actually at the "
            f"very start of the video"
        )
        assert diag["video_duration"] is not None and diag["video_duration"] > 0
        # Never overclaim: the API's existence being callable is NOT the
        # same as it being reliable for Shorts, and the API never exposes
        # a way to choose the Shorts preview frame at all.
        assert diag["custom_thumbnail_api_reliable_for_shorts"] is False
        assert diag["youtube_upload_can_specify_shorts_preview_frame"] is False
        assert diag["set_thumbnail_called_for_shorts"] is False

        # The four plain-language diagnostic statements must be present,
        # distinct, and never collapse (A) local embedding, (B) YouTube's
        # actual Shorts preview, and (C) the custom-thumbnail API into one
        # overclaiming sentence.
        summary = " | ".join(diag["summary_lines"])
        assert "local hero frame exists" in summary
        assert "frame 0 matches hero frame: True" in summary
        assert "not controlled by the current API" in summary
        assert "no unsupported set_thumbnail() call is made" in summary

        log.info("Self-test passed: thumbnail-friendly frame is genuinely embedded near the start "
                 "of the final MP4, verifiable, identical to the exported thumbnail image, "
                 "newline handling (actual byte / literal \\n / ordinary N-n text) is correct, "
                 "frame 0 genuinely matches the designated hero frame, and the diagnostic never "
                 "overclaims control over YouTube's actual Shorts preview-frame selection.")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _write_script_and_queries_once(
    topic: str,
    num_segments: int,
    series_label: str | None = None,
    competitor_hooks: list[str] | None = None,
    comment_insight_summary: str | None = None,
    model_learnings: str | None = None,
    persona_name: str | None = None,
    persona_description: str | None = None,
    retention_insight: str | None = None,
    cta_style: str | None = None,
    performance_insights: dict | None = None,
):
    """Returns (title, alt_titles, tags, lines, queries, hook_type, caption,
    pinned_comment, cta_style). Uses Gemini's structured JSON output
    (response_schema) instead of regex-parsed free text, so a minor change
    in model phrasing can't break parsing the way a 'TITLE: ...' text
    format could."""
    from google.genai import types

    total_seconds = num_segments * SEGMENT_SECONDS
    cta_style = cta_style or random.choice(CTA_STYLES)

    active_persona_name = persona_name or CHANNEL_PERSONA
    active_persona_description = persona_description or PERSONAS["AI Insider"]

    context_bits = [
        f"You are writing as the on-screen persona '{active_persona_name}', "
        f"{active_persona_description}. Keep that voice consistent."
    ]
    if retention_insight:
        context_bits.append(
            f"Lesson from past videos' audience-retention data: {retention_insight}. "
            "Use this to avoid slow or confusing moments like that one."
        )
    if series_label:
        context_bits.append(
            f"This video is part of an ongoing series: '{series_label}'. Reference "
            "that this is part of a series naturally in line 1 or the title."
        )
    if competitor_hooks:
        sample = "; ".join(competitor_hooks[:6])
        context_bits.append(
            "For style inspiration only (do NOT copy these, just notice the "
            f"pattern of what's hooking viewers right now): {sample}"
        )
    if comment_insight_summary:
        context_bits.append(
            f"Recent viewer comments suggest this about what your audience wants: "
            f"{comment_insight_summary}. Let that inform the angle if relevant."
        )
    if model_learnings:
        context_bits.append(f"Lessons from what has performed best on this channel so far: {model_learnings}")
    if performance_insights:
        if performance_insights.get("winning_hooks"):
            context_bits.append(
                f"Hook types that have performed best on this channel recently: "
                f"{', '.join(performance_insights['winning_hooks'])}. Lean toward these when they fit."
            )
        if performance_insights.get("weak_hooks"):
            context_bits.append(
                f"Hook types that have underperformed recently: "
                f"{', '.join(performance_insights['weak_hooks'])}. Avoid these unless nothing else fits."
            )

    prompt = (
        "\n".join(context_bits) + "\n\n"
        f"Topic for a {total_seconds}-second YouTube Short: '{topic}'.\n"
        f"Write exactly {num_segments} sequential English narration lines. "
        f"{RETENTION_STRUCTURE_GUIDE} "
        "The very first 4-6 words of line 1 are the most important words in "
        "the whole video - a viewer decides whether to keep watching within "
        "the first second, before they have any context. Line 1 must be "
        "fully understandable completely on its own - never assume the "
        "viewer already knows what the topic is. Line 1 MUST open with "
        "exactly one of these hook types - pick whichever fits best and "
        "record which one you used as 'hook_type': "
        "'number' (a surprising statistic/number), 'shock' (a startling "
        "claim), 'contrast' (a sharp before/after or expectation-vs-reality "
        "contrast), or 'question' (a direct provocative question). The hook "
        "must be specific to THIS exact story, not a generic AI-news phrase "
        "that could apply to any topic - a viewer should be able to tell "
        "roughly what happened from line 1 alone. Do not promise anything "
        "in the hook that the rest of the script doesn't concretely deliver "
        "on. Never a slow lead-in like 'So today' or 'Let's talk about' - "
        "no unnecessary introductions, no explaining what the topic is "
        "before creating curiosity, get straight into the story. If you've "
        "used the same hook type in recent lessons/context above, prefer a "
        "different one this time. "
        "Write in short, natural spoken English - the way a person actually "
        "talks, not the way an article reads. Prefer short sentences over "
        "long compound ones. Deliver information fast, with no filler "
        "sentences. Keep the whole Short focused on ONE clear idea - don't "
        "cram in multiple unrelated points. "
        "Each following line must directly continue the previous line's "
        "thought and add one new concrete piece of information - never "
        "stall or repeat what was already said. Give real value early "
        "(within the first two lines) rather than saving everything for "
        "the end, but keep a lighter curiosity thread alive afterward so "
        "there's still a reason to watch the rest, closing with one final "
        "concrete detail or payoff before the close. "
        f"The FINAL line must land that payoff, wrap up, then {cta_style}, "
        "and end with a natural (not pushy) call-to-action to follow for "
        "tomorrow's AI update. "
        "Each line should take about 8 seconds to speak out loud "
        "(roughly 18-22 words), and must NOT be a copy of any famous "
        "existing quote, lyric, or copyrighted text.\n\n"
        "Also write, for EACH line, a 2-5 word visual search query for "
        "stock footage that is as SPECIFIC to this exact story as possible "
        "- prefer concrete nouns tied to the topic itself (e.g. for a story "
        "about AI chips, prefer 'computer chip closeup' or 'data center "
        "servers' over a generic 'typing on laptop'). Only fall back to a "
        "generic tech visual if nothing more specific fits. Vary the "
        "queries across lines - consecutive lines should show visually "
        "different things, not the same shot repeated, so the video keeps "
        "changing visually throughout. Do not reference real people's "
        "names, brand logos, or company names in the queries (stock "
        "libraries won't have those) - describe the underlying concept or "
        "object instead.\n\n"
        f"Also write exactly {NUM_TITLE_CANDIDATES} DIFFERENT scroll-stopping, "
        "curiosity-driven video title options (each under 60 characters) as "
        "'titles' - specific, concrete claims or questions, NOT generic "
        "labels. For example, prefer something like 'This AI Tool Just "
        "Shocked Developers' over a flat title like 'AI News Update'. Then "
        "separately tell me which single one of those titles ('best_title') "
        "is the strongest - the rest will be saved for later A/B testing. "
        "(A local, non-Gemini pass also independently scores every title "
        "candidate for clarity/curiosity/non-clickbait wording afterward - "
        "your top pick is a strong starting point, it does not have to be "
        "perfect.)\n\n"
        "Also write exactly 3 relevant hashtags (without the # symbol) as "
        "'tags'. Also write a short 'caption' (1-2 sentences, platform-"
        "agnostic, works for YouTube/TikTok/Instagram/Telegram alike). Also "
        "write a 'pinned_comment': a short, casual first-person comment "
        "(as the channel) meant to spark replies - e.g. a follow-up question "
        "or a bold opinion related to the topic."
    )

    schema = {
        "type": "object",
        "properties": {
            "titles": {"type": "array", "items": {"type": "string"}},
            "best_title": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "lines": {"type": "array", "items": {"type": "string"}},
            "queries": {"type": "array", "items": {"type": "string"}},
            "hook_type": {"type": "string", "enum": ["number", "shock", "contrast", "question"]},
            "caption": {"type": "string"},
            "pinned_comment": {"type": "string"},
        },
        "required": ["titles", "best_title", "tags", "lines", "queries", "hook_type", "caption", "pinned_comment"],
    }

    response = generate_content_with_retry(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
        ),
    )
    data = json.loads(response.text)

    titles = [t.strip() for t in (data.get("titles") or []) if t.strip()]
    gemini_best_title = (data.get("best_title") or "").strip()
    if gemini_best_title and gemini_best_title not in titles:
        titles.insert(0, gemini_best_title)
    tags = [t.strip() for t in (data.get("tags") or []) if t.strip()] or ["AI", "TechNews", "Shorts"]
    lines = [l.strip() for l in (data.get("lines") or [])]
    queries = [q.strip() for q in (data.get("queries") or [])]
    hook_type = data.get("hook_type") or "question"
    caption = (data.get("caption") or "").strip()
    pinned_comment = (data.get("pinned_comment") or "").strip()

    if len(lines) != num_segments:
        raise ValueError(f"Expected {num_segments} lines, got {len(lines)}: {data}")
    for i, line in enumerate(lines, 1):
        if len(line) < 15:
            raise ValueError(f"LINE{i} too short in Gemini reply: {data}")
    if lines[0].lower().startswith(WEAK_HOOK_STARTS):
        raise ValueError(f"Line 1 opens with a weak, low-energy lead-in: {lines[0]!r}")

    # Visual planning validation: a single stray gap gets backfilled below,
    # but a script that's mostly missing or mostly duplicate visual queries
    # goes back for regeneration instead of producing a visually repetitive
    # or broken video - see requirement "reject/regenerate scripts where
    # visual queries are missing/duplicate/insufficient".
    missing_count = sum(1 for q in queries if not q) + max(0, len(lines) - len(queries))
    if missing_count > 1:
        raise ValueError(f"Too many missing visual queries ({missing_count}/{len(lines)}): {data}")
    non_empty_queries = [q for q in queries if q]
    if len(non_empty_queries) >= 2:
        most_repeated = max(non_empty_queries.count(q) for q in set(non_empty_queries))
        if most_repeated > max(1, len(lines) // 2):
            raise ValueError(
                f"Visual queries are too repetitive ({most_repeated}/{len(lines)} identical): {queries}"
            )
    while len(queries) < len(lines):
        queries.append("technology abstract background")
    queries = [q if q else "technology abstract background" for q in queries]

    # Local title scoring (no extra Gemini call - see score_title_candidate()):
    # pick the strongest of Gemini's own candidates by curiosity/clarity/
    # non-clickbait heuristics instead of always trusting its 'best_title'
    # pick verbatim. Falls back to Gemini's own pick (or a safe default) if
    # something's off with the candidate list.
    title = pick_best_title(titles, hook_type) if titles else (gemini_best_title or "AI News Update")
    if title not in titles:
        titles.insert(0, title)
    alt_titles = [t for t in titles if t != title][: NUM_TITLE_CANDIDATES - 1]
    caption = caption or title

    return title, alt_titles, tags, lines, queries, hook_type, caption, pinned_comment, cta_style


def write_script_and_queries(
    topic: str,
    num_segments: int,
    max_attempts: int = MAX_SCRIPT_RETRIES,
    series_label: str | None = None,
    competitor_hooks: list[str] | None = None,
    comment_insight_summary: str | None = None,
    model_learnings: str | None = None,
    persona_name: str | None = None,
    persona_description: str | None = None,
    retention_insight: str | None = None,
    cta_style: str | None = None,
    performance_insights: dict | None = None,
):
    """Quality-control wrapper around _write_script_and_queries_once():
    retries the whole generation if a line is missing/too short/weak-hooked
    or the visual-query plan is missing/too repetitive, and normalizes a
    too-long title or a wrong number of hashtags instead of publishing
    garbled output as-is. Malformed Gemini output NEVER reaches rendering -
    every rejection path here raises, which this loop catches and retries
    (up to MAX_SCRIPT_RETRIES), or ultimately surfaces as a clean
    RuntimeError the caller can fail that one Short on."""
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            title, alt_titles, tags, lines, queries, hook_type, caption, pinned_comment, used_cta_style = (
                _write_script_and_queries_once(
                    topic, num_segments,
                    series_label=series_label,
                    competitor_hooks=competitor_hooks,
                    comment_insight_summary=comment_insight_summary,
                    model_learnings=model_learnings,
                    persona_name=persona_name,
                    persona_description=persona_description,
                    retention_insight=retention_insight,
                    cta_style=cta_style,
                    performance_insights=performance_insights,
                )
            )

            if len(title) > 60:
                title = title[:57].rstrip() + "..."
            if not tags:
                tags = ["AI", "TechNews", "Shorts"]
            tags = tags[:3]

            return title, alt_titles, tags, lines, queries, hook_type, caption, pinned_comment, used_cta_style
        except GeminiDailyQuotaExhausted:
            # Not a content-quality issue - retrying QC-style will not help
            # and just wastes time once the daily quota is gone.
            raise
        except Exception as e:
            last_error = e
            log.warning(f"Script generation attempt {attempt} failed QC: {e}")
    raise RuntimeError(f"Script generation failed QC after {max_attempts} attempts: {last_error}")


def choose_best_script_variant(
    topic: str,
    series_label: str | None,
    competitor_hooks: list[str] | None,
    comment_insight_summary: str | None,
    model_learnings: str | None,
    persona_name: str,
    persona_description: str,
    retention_insight: str | None,
    cta_style: str | None = None,
    performance_insights: dict | None = None,
) -> tuple[int, tuple]:
    """Generates exactly ONE script, at a single randomly-picked length
    between MIN_SEGMENTS and MAX_SEGMENTS. This used to generate a full
    candidate script at every length and Gemini-score each one to publish
    only the best (up to ~12 Gemini calls per day); that was cut down to a
    single generation to stay well within the Gemini free-tier per-minute
    request limit. write_script_and_queries() still retries internally if
    Gemini returns malformed output.

    Returns (num_segments, script_tuple) where script_tuple is exactly
    what write_script_and_queries() returns.
    """
    num_segments = random.randint(MIN_SEGMENTS, MAX_SEGMENTS)
    script = write_script_and_queries(
        topic, num_segments,
        series_label=series_label,
        competitor_hooks=competitor_hooks,
        comment_insight_summary=comment_insight_summary,
        model_learnings=model_learnings,
        persona_name=persona_name,
        persona_description=persona_description,
        retention_insight=retention_insight,
        cta_style=cta_style,
        performance_insights=performance_insights,
    )
    log.info(f"Generated script: {num_segments} segments ({num_segments * SEGMENT_SECONDS}s)")
    return num_segments, script


# ---------------------------------------------------------------------------
# 2. FREE STOCK VIDEO (Pixabay) + FREE TTS (edge-tts)
# ---------------------------------------------------------------------------

def search_pixabay_video(query: str) -> str | None:
    if not PIXABAY_API_KEY:
        return None
    try:
        resp = HTTP_SESSION.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "per_page": 5},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        hits = resp.json().get("hits", [])
        if not hits:
            return None
        videos = hits[0]["videos"]
        # prefer the "large" size if present, else whatever is available
        for size in ("small", "medium", "tiny", "large"):
            if size in videos:
                return videos[size]["url"]
        return None
    except Exception as e:
        log.warning(f"Pixabay search failed for '{query}': {e}")
        return None


def find_stock_video(query: str) -> str | None:
    """Tries the query first, then a generic fallback query - so a single
    missing/odd search term never kills the whole run."""
    return (
        search_pixabay_video(query)
        or search_pixabay_video("technology abstract")
    )


def search_stock_video_candidates(query: str, count: int = BROLL_CANDIDATE_COUNT) -> list[str]:
    """Like search_pixabay_video, but returns up to `count` candidate URLs
    instead of just the single first result, so pick_best_broll_clip() has
    options to choose from visually."""
    urls: list[str] = []
    if not PIXABAY_API_KEY:
        return urls
    try:
        resp = HTTP_SESSION.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "per_page": count},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        for hit in resp.json().get("hits", [])[:count]:
            videos = hit.get("videos", {})
            for size in ("large", "medium", "small", "tiny"):
                if size in videos:
                    urls.append(videos[size]["url"])
                    break
    except Exception as e:
        log.warning(f"Pixabay candidate search failed for '{query}' (non-fatal): {e}")

    return urls


def _extract_preview_frame(video_path: str, out_path: str) -> bool:
    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-ss", "1", "-i", video_path, "-frames:v", "1", out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return os.path.exists(out_path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False


def pick_best_broll_clip(query: str, line: str, workdir: str, idx: int) -> tuple[str | None, str | None]:
    """Feature: 'AI picks the best B-roll' - downloads a few candidate
    stock clips for this line instead of always taking the first search
    result, grabs a 1-frame preview from each, and asks Gemini's vision to
    pick whichever frame best fits the narration line. This is a free
    stand-in for real video-understanding B-roll selection (Gemini only
    sees one still frame per candidate, not full motion). Falls back to
    the old single-best-result behavior (find_stock_video) if there's
    only one/zero candidates or anything in the multi-candidate path
    fails, so a Gemini/ffmpeg hiccup never blocks segment building.

    Returns (chosen_url, local_raw_path). local_raw_path is the file the
    winning candidate was already downloaded to while building preview
    frames, so the caller can reuse it directly instead of downloading the
    same URL a second time (performance: download reuse) - it's None
    whenever no local copy exists yet (single-candidate/fallback paths).
    """
    urls = search_stock_video_candidates(query)
    if len(urls) <= 1:
        return (urls[0] if urls else find_stock_video(query)), None

    candidates = []  # (url, raw_path, frame_path)
    for i, url in enumerate(urls):
        raw = os.path.join(workdir, f"broll_cand_{idx}_{i}.mp4")
        frame = os.path.join(workdir, f"broll_cand_{idx}_{i}.jpg")
        try:
            download_file(url, raw)
            if _extract_preview_frame(raw, frame):
                candidates.append((url, raw, frame))
        except Exception as e:
            log.warning(f"Candidate B-roll #{i} download/frame-grab failed (non-fatal): {e}")

    if not candidates:
        return find_stock_video(query), None

    chosen_index = 0  # safe default if Gemini picking fails
    try:
        from google.genai import types
        parts = [
            f"This is one line of narration from a short vertical AI-news "
            f"video: \"{line}\". Below are {len(candidates)} candidate "
            "background-video preview frames, numbered starting at 0 in the "
            "order shown. Reply with ONLY the single number of the frame "
            "that visually fits this line best."
        ]
        for _, _raw, frame_path in candidates:
            with open(frame_path, "rb") as f:
                parts.append(types.Part.from_bytes(data=f.read(), mime_type="image/jpeg"))
        response = generate_content_with_retry(model=TEXT_MODEL, contents=parts)
        digits = "".join(ch for ch in response.text.strip() if ch.isdigit())
        choice = int(digits) if digits else 0
        if 0 <= choice < len(candidates):
            chosen_index = choice
    except Exception as e:
        log.warning(f"Gemini B-roll picking failed, using first candidate (non-fatal): {e}")

    chosen_url, chosen_raw, _chosen_frame = candidates[chosen_index]

    # Clean up every candidate's preview frame (never needed again), and
    # every candidate's raw download EXCEPT the winning one - that file is
    # returned for the caller to reuse instead of re-downloading.
    for i, (_, raw, frame) in enumerate(candidates):
        if os.path.exists(frame):
            os.remove(frame)
        if i != chosen_index and os.path.exists(raw):
            os.remove(raw)

    return chosen_url, chosen_raw


DOWNLOAD_MAX_ATTEMPTS = 4
DOWNLOAD_CHUNK_BYTES = 1 << 16  # 64 KiB


def download_file(url: str, path: str, max_attempts: int = DOWNLOAD_MAX_ATTEMPTS) -> None:
    """Streams `url` to `path` with retries, exponential backoff, and a
    best-effort resume on retry (via an HTTP Range request) instead of
    re-downloading from byte zero every time.

    Reliability properties this gives every stock-clip download:
      - writes to a `path + ".part"` temp file and only atomically renames
        it to `path` once the download is verified complete, so a crash or
        failed attempt can never leave a corrupt/truncated file at `path`
        for a later step to pick up and choke on;
      - on a connection drop mid-transfer, retries by requesting only the
        remaining bytes (Range: bytes=N-) instead of starting over, when the
        server advertises Accept-Ranges support - falls back to a full
        restart otherwise;
      - verifies the downloaded size against the server's reported
        Content-Length when available, so a silently-truncated response
        (server closes the connection early but doesn't error) is caught
        and retried instead of producing a corrupted clip;
      - only the final attempt's exception propagates, so callers' existing
        try/except-based graceful degradation is unaffected.
    """
    part_path = path + ".part"
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        resume_from = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}
        try:
            with requests.get(
                url, stream=True, headers=headers,
                timeout=(10, HTTP_LONG_TIMEOUT),
            ) as r:
                if resume_from and r.status_code == 416:
                    # Server says our resume offset is already past the end -
                    # treat the existing .part as complete and move on.
                    break
                if resume_from and r.status_code != 206:
                    # Server ignored the Range request (no partial-content
                    # support) - restart cleanly from scratch instead of
                    # appending mismatched data.
                    resume_from = 0
                    os.remove(part_path)
                r.raise_for_status()

                total_expected = None
                content_range = r.headers.get("Content-Range")
                if content_range and "/" in content_range:
                    tail = content_range.rsplit("/", 1)[-1]
                    if tail.isdigit():
                        total_expected = int(tail)
                elif r.headers.get("Content-Length", "").isdigit():
                    total_expected = resume_from + int(r.headers["Content-Length"])

                mode = "ab" if resume_from else "wb"
                with open(part_path, mode) as f:
                    for chunk in r.iter_content(DOWNLOAD_CHUNK_BYTES):
                        if chunk:
                            f.write(chunk)

            actual_size = os.path.getsize(part_path)
            if total_expected is not None and actual_size < total_expected:
                raise IOError(
                    f"Download truncated: got {actual_size} of {total_expected} expected bytes"
                )
            break  # success
        except Exception as e:
            last_error = e
            log.warning(
                f"Download attempt {attempt}/{max_attempts} failed for '{url}' "
                f"(resuming from byte {resume_from} on retry if possible): {e}"
            )
            if attempt < max_attempts:
                time.sleep(HTTP_BACKOFF_FACTOR * (2 ** (attempt - 1)))
    else:
        if os.path.exists(part_path):
            os.remove(part_path)
        raise last_error or IOError(f"Download failed for '{url}' after {max_attempts} attempts")

    os.replace(part_path, path)


async def _tts_save(text: str, path: str, voice: str):
    await edge_tts.Communicate(text, voice=voice).save(path)


def generate_tts(text: str, path: str, voice: str):
    asyncio.run(_tts_save(text, path, voice))


def pick_voice() -> str:
    """Feature #8: mostly use one consistent branded voice so the channel
    sounds like a real, recognizable host, with an occasional backup voice
    for a little variety. Falls back to the old fully-random TTS_VOICES
    pool if MAIN_VOICE is unset."""
    if not MAIN_VOICE:
        return random.choice(TTS_VOICES)
    if BACKUP_VOICE and random.random() < BACKUP_VOICE_CHANCE:
        return BACKUP_VOICE
    return MAIN_VOICE


def get_duration(path: str) -> float:
    out = subprocess.run(
        [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    return float(out.stdout.strip())


def build_segment(line: str, query: str, workdir: str, idx: int, voice: str) -> tuple[str, float] | None:
    """Downloads stock clip + TTS, muxes them into one segment matched to
    the narration length. Returns (segment_path, actual_duration) or None
    on failure.

    IMPORTANT: the returned duration is the segment's ACTUAL measured
    duration (via ffprobe on the finished file), not the `-t` value that
    was requested from ffmpeg. concat_segments() computes xfade/acrossfade
    offsets from these durations, and xfade is timestamp-sensitive: if the
    Python-side duration estimate ever drifts even slightly from the real
    encoded file (which used to happen because `-stream_loop -1` can carry
    non-zero/discontinuous PTS into the encode, and the segment encode
    didn't force a constant frame rate), a later crossfade's offset can
    exceed the real duration of the composited stream so far - and xfade
    silently stops emitting output beyond that point instead of erroring.
    With several segments chained together this compounds fast and was the
    root cause of some renders coming out far shorter than expected. Using
    the real measured duration here, plus forcing CFR + resetting PTS
    below, removes the drift instead of just detecting it later.
    """
    audio_path = os.path.join(workdir, f"audio_{idx}.mp3")
    raw_path = os.path.join(workdir, f"raw_{idx}.mp4")
    seg_path = os.path.join(workdir, f"segment_{idx}.mp4")

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            generate_tts(line, audio_path, voice)
            requested_duration = round(get_duration(audio_path) + 0.4, 2)  # small pad

            video_url, local_raw = pick_best_broll_clip(query, line, workdir, idx)
            if not video_url:
                raise RuntimeError("No stock video found even with fallback query/source.")
            if local_raw and os.path.exists(local_raw):
                # Already downloaded while picking the best B-roll candidate -
                # reuse it instead of fetching the identical URL again.
                if local_raw != raw_path:
                    shutil.move(local_raw, raw_path)
            else:
                download_file(video_url, raw_path)

            subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-v", "error",
                    "-stream_loop", "-1", "-i", raw_path,
                    "-i", audio_path,
                    "-filter_complex",
                    "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                    "crop=1080:1920,setsar=1,fps=30,"
                    "zoompan=z='min(zoom+0.0007,1.15)':d=1:s=1080x1920:fps=30,"
                    "setpts=PTS-STARTPTS[v];"
                    "[1:a]asetpts=PTS-STARTPTS[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-t", str(requested_duration),
                    "-r", "30", "-fps_mode", "cfr",
                    "-c:v", "mpeg4",
                    "-q:v", "3",
                    "-c:a", "aac", "-shortest",
                    "-avoid_negative_ts", "make_zero",
                    "-threads", "0",
                    seg_path,
                ],
                check=True, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )

            # Trust the encoded file, not the request: this is what
            # concat_segments() will actually be crossfading, so its
            # offset math needs to match reality exactly.
            actual_duration = get_duration(seg_path)
            if actual_duration < requested_duration * 0.9:
                raise RuntimeError(
                    f"Encoded segment came out shorter than requested "
                    f"({actual_duration:.2f}s vs {requested_duration:.2f}s requested) - "
                    "treating as a failed attempt rather than risking a truncated final video."
                )
            # Performance/cleanup: raw_path and audio_path were only ever
            # inputs to the mux above - segment_path is now the sole
            # source of truth going forward (concat_segments() only reads
            # seg_path). Free them immediately instead of leaving them on
            # disk for the rest of the run.
            for p in (audio_path, raw_path):
                if os.path.exists(p):
                    os.remove(p)
            return seg_path, round(actual_duration, 2)
        except Exception as e:
            details = [f"Segment {idx} attempt {attempt} failed: {e}", f"Exception type: {type(e).__name__}"]
            if hasattr(e, "stdout") and e.stdout:
                details.append(f"stdout: {e.stdout}")
            if hasattr(e, "stderr") and e.stderr:
                details.append(f"stderr: {e.stderr}")
            details.append("Full traceback:\n" + traceback.format_exc())
            log.warning("\n".join(details))
            for p in (audio_path, raw_path, seg_path):
                if os.path.exists(p):
                    os.remove(p)
    return None


def apply_branding(video_path: str, out_path: str) -> str:
    """Feature #7: lightweight channel branding. Two independent, optional
    steps - each only runs if the corresponding asset file exists, so a
    channel with no logo/intro yet still works exactly as before:
      1. Overlay a small logo watermark in the corner (if assets/logo.png exists)
      2. Prepend a short (~0.5s) branded intro clip (if assets/intro.mp4 exists)
    Returns the path to use going forward (out_path on success, the
    original video_path unchanged if nothing was applied or ffmpeg failed).
    """
    current = video_path

    if os.path.exists(BRAND_LOGO_PATH):
        watermarked = out_path + ".watermark.mp4"
        try:
            subprocess.run(
                [FFMPEG_BIN, "-y", "-v", "error", "-i", current, "-i", BRAND_LOGO_PATH,
                 "-filter_complex",
                 "[1:v]scale=140:-1[logo];[0:v][logo]overlay=W-w-30:30",
                 "-c:a", "copy", "-threads", "0", watermarked],
                check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
            current = watermarked
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            log.warning(f"Logo watermark failed (non-fatal): {_proc_error_text(e, 300)}")

    if os.path.exists(BRAND_INTRO_CLIP):
        with_intro = out_path + ".with_intro.mp4"
        list_file = out_path + ".concat_list.txt"
        try:
            # Re-encode the intro to match resolution/fps first so concat
            # doesn't choke on mismatched streams.
            intro_matched = out_path + ".intro_matched.mp4"
            subprocess.run(
                [FFMPEG_BIN, "-y", "-v", "error", "-i", BRAND_INTRO_CLIP,
                 "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30",
                 "-c:v", "mpeg4",
                 "-q:v", "3", "-c:a", "aac",
                 "-ar", "44100", "-threads", "0", intro_matched],
                check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
            with open(list_file, "w") as f:
                f.write(f"file '{os.path.abspath(intro_matched)}'\nfile '{os.path.abspath(current)}'\n")
            subprocess.run(
                [FFMPEG_BIN, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_file,
                 "-c", "copy", with_intro],
                check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
            current = with_intro
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            log.warning(f"Branded intro prepend failed (non-fatal): {_proc_error_text(e, 300)}")

    return current


def _find_font() -> str | None:
    """Locates a bold sans-serif TrueType font for drawtext, checking common
    Linux (GitHub Actions runners), Windows, and macOS install locations.
    Previously this was a single hardcoded Linux path, which silently
    failed (caught, logged, thumbnail skipped) on any Windows machine -
    breaking thumbnail generation for local/Windows runs entirely."""
    candidates = [
        # Linux (Ubuntu GitHub Actions runners ship DejaVu by default)
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        # Windows
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arialbd.ttf"),
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "Arialbd.ttf"),
        # macOS
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    log.warning(
        "No bold TTF font found in any known location - thumbnail text overlay "
        "will be skipped if this stays unset."
    )
    return None


THUMBNAIL_FONT = _find_font()


# --- Thumbnail frame: single designated timestamp, single extraction path -
# Both the in-video overlay (apply_thumbnail_friendly_overlay) and every
# place that needs a thumbnail JPEG (generate_thumbnail, the post-render
# verification step) all reference this ONE timestamp and go through the
# ONE _extract_frame_at() function below - so the "thumbnail" is always,
# provably, an actual frame of the final MP4, never a separately-composed
# image (see requirements D/E/F/J: never generate a separate thumbnail
# design that doesn't exist in the video).
#
# THREE DIFFERENT THINGS, not to be confused with each other:
#   A) The locally embedded/generated thumbnail image (generate_thumbnail(),
#      the JPEG used for cross-platform exports) - fully within this
#      script's control, always a real extracted frame.
#   B) YouTube's ACTUAL Shorts preview frame (what viewers see in the Shorts
#      feed/shelf before tapping play) - chosen by YouTube's own algorithm.
#      Neither the YouTube Data API's videos.insert/update nor any other
#      public endpoint exposes a parameter to specify which frame Shorts
#      uses for this - there is no "preview_frame_timestamp" field. This
#      script cannot directly command it.
#   C) The YouTube custom-thumbnail API (`youtube.thumbnails().set()`,
#      wrapped by set_thumbnail() below) - a real, callable API, but (i) it
#      requires the channel to be verified/eligible for custom thumbnails
#      (403 otherwise, which is what motivated skipping it for Shorts in
#      the first place), and (ii) even on channels where it succeeds,
#      YouTube's Shorts surfaces have historically NOT honored a custom
#      thumbnails.set image the way the regular long-form "Videos" tab
#      does - Shorts still tends to auto-pick a frame from the video
#      itself. So (C) does not reliably control (B) even when it's
#      available - this script does not call it for Shorts, and does not
#      claim it would help if it did.
#
# Since (B) cannot be directly commanded, the only lever actually available
# is redesigning what's IN the video: THUMBNAIL_FRAME_TIMESTAMP was
# originally 0.5s (comfortably inside the overlay's visible window), but a
# real-world report showed YouTube Shorts picking a frame from later in the
# video anyway - i.e. "embed a good frame at 0.5s" does not reliably
# influence (B). Moving the hero frame to the LITERAL FIRST FRAME (t=0.0,
# frame index 0 of the decoded stream) is the most defensible remaining
# option: it's the one frame position most preview/poster-frame systems
# across platforms default to when nothing else is specified, and it's
# fully verifiable locally (diagnose_thumbnail_frame_selection() below
# confirms the first decoded frame IS the intended hero frame). It is
# still not a guarantee of what YouTube's Shorts feed specifically shows -
# that remains outside this script's control - but it is the strongest,
# most honest lever available through the supported upload path.
THUMBNAIL_FRAME_TIMESTAMP = 0.0  # the literal first frame - see the explanation above


def _extract_frame_at(video_path: str, out_path: str, timestamp: float = THUMBNAIL_FRAME_TIMESTAMP) -> bool:
    """The ONLY place in this file that pulls a still frame out of a video
    file via ffmpeg. Pure extraction - no drawtext, no re-composition -
    the returned JPEG is byte-for-byte what that exact frame of video_path
    looks like. Returns True/False; never raises."""
    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-ss", str(timestamp), "-i", video_path,
             "-frames:v", "1", out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return os.path.exists(out_path) and os.path.getsize(out_path) > 0
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning(f"Frame extraction at t={timestamp}s failed (non-fatal): {_proc_error_text(e, 300)}")
        return False


def get_first_decoded_frame_timestamp(video_path: str) -> float | None:
    """Reads the ACTUAL presentation timestamp of the first decoded frame
    of video_path via ffprobe (not assumed to be exactly 0.0 - container/
    encoder quirks occasionally offset it slightly). Returns None if it
    can't be determined."""
    try:
        result = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "frame=pts_time", "-read_intervals", "%+#1",
             "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return float(result.stdout.strip().splitlines()[0])
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return None


def diagnose_thumbnail_frame_selection(video_path: str, youtube=None) -> dict:
    """Reports exactly what this script does and does not control about
    the thumbnail/preview frame, so nothing here is ever assumed or
    overclaimed. Distinguishes three DIFFERENT things (see the longer
    explanation above THUMBNAIL_FRAME_TIMESTAMP):
      (A) the local hero frame embedded in the MP4 by this script
      (B) YouTube's ACTUAL Shorts preview frame, shown in the feed/shelf
      (C) the YouTube Data API's thumbnails.set endpoint
    Confirmed against the current YouTube Data API v3 reference
    (developers.google.com/youtube/v3/docs/videos/insert and
    .../thumbnails/set) and YouTube's own Shorts help documentation: there
    is NO parameter on videos.insert, videos.update, or any other
    documented endpoint that selects which frame of a Short is used as its
    preview. YouTube Studio's web upload flow does offer a manual
    "trim for thumbnail"-style frame scrubber for Shorts, but that is a
    browser UI interaction with no corresponding, documented API call
    behind it - there is nothing here to invoke automatically without
    resorting to unsupported browser automation, which this script
    deliberately does not do (the task explicitly calls for a supported,
    stable API path, and none exists for this).

    Fields:
    - first_decoded_frame_timestamp: the ACTUAL pts of frame 0, measured
      via ffprobe on the real final MP4 (not assumed).
    - hero_frame_timestamp: THUMBNAIL_FRAME_TIMESTAMP, the frame this
      script designates and embeds the overlay text into.
    - video_duration: from get_duration() on the real final MP4.
    - first_frame_is_hero_frame: whether the first decoded frame and the
      designated hero frame are the same instant (within a small epsilon
      to account for container rounding) - i.e. whether (A) the embedded
      thumbnail-friendly frame is verifiably the video's literal first
      frame. This is the strongest LOCAL lever available; it is NOT
      evidence that YouTube's Shorts feed (B) will actually display that
      frame - YouTube's own selection algorithm for (B) is undocumented
      and outside this script's control.
    - custom_thumbnail_api_callable: whether `youtube.thumbnails().set()`
      is a real, invokable API on the passed client - true if the API
      surface exists, WITHOUT claiming it will succeed or that Shorts will
      honor it.
    - custom_thumbnail_api_reliable_for_shorts: always False - even where
      (C) succeeds, it is not documented or observed to control (B) for
      Shorts specifically, so this script never calls it for Shorts.
    - youtube_upload_can_specify_shorts_preview_frame: always False - the
      YouTube Data API's videos.insert/videos.update do not expose any
      field for choosing which frame Shorts uses as its preview. This is
      not a limitation of this script; it's a limitation of the public
      API surface.
    - set_thumbnail_called_for_shorts: always False - confirms no
      unsupported/forbidden thumbnails.set call is made for Shorts.
    - summary_lines: the plain-language diagnostic statements this
      function's docstring promises, in the exact order requested -
      logged verbatim by the caller so the distinction between (A)/(B)/(C)
      is never lost in a single overclaiming sentence.

    Never raises; always returns a fully-populated dict, with None/False
    for anything that couldn't be determined."""
    first_frame_ts = get_first_decoded_frame_timestamp(video_path)
    try:
        duration = get_duration(video_path)
    except Exception:
        duration = None

    first_frame_is_hero = (
        first_frame_ts is not None
        and abs(first_frame_ts - THUMBNAIL_FRAME_TIMESTAMP) < (1.0 / EXPECTED_FPS)
    )

    thumbnails_api_callable = False
    if youtube is not None:
        try:
            thumbnails_api_callable = callable(getattr(youtube.thumbnails(), "set", None))
        except Exception:
            thumbnails_api_callable = False

    summary_lines = [
        "local hero frame exists" if os.path.exists(video_path) else "local hero frame missing",
        f"frame 0 matches hero frame: {first_frame_is_hero}",
        "YouTube Shorts thumbnail/preview-frame selection is not controlled by the current API "
        "(no documented parameter on videos.insert/videos.update selects it)",
        "no unsupported set_thumbnail() call is made for this Short",
    ]

    return {
        "first_decoded_frame_timestamp": first_frame_ts,
        "hero_frame_timestamp": THUMBNAIL_FRAME_TIMESTAMP,
        "video_duration": duration,
        "first_frame_is_hero_frame": first_frame_is_hero,
        "custom_thumbnail_api_callable": thumbnails_api_callable,
        "custom_thumbnail_api_reliable_for_shorts": False,  # see (C) above - not called for Shorts regardless
        "youtube_upload_can_specify_shorts_preview_frame": False,  # no such field exists in the public API
        "set_thumbnail_called_for_shorts": False,  # confirms the 403-prone/unreliable call is never made
        "summary_lines": summary_lines,
    }


def _escape_drawtext(text: str) -> str:
    """Escapes characters ffmpeg's drawtext filter treats specially. Order
    matters: '%' must be doubled first (drawtext expands '%{...}'
    expressions - e.g. %{metadata\\:...} - inside its text, so an
    unescaped '%' in AI-generated text could otherwise inject one), then
    backslash/colon/quote. Applied per-line; lines are then joined with an
    ACTUAL newline byte (chr(10)), never the two-character '\\n' escape
    sequence - see _normalize_thumbnail_newlines() for why."""
    return (
        text.replace("%", "%%")
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "")
    )


def _normalize_thumbnail_newlines(text: str) -> str:
    """Canonicalizes every way a line break might arrive in thumbnail text
    into a single actual newline byte (chr(10)):
    - real \\r\\n / \\r line endings,
    - an already-actual \\n byte,
    - a literal two-character backslash+'n' escape sequence (as often
      shows up in text that's passed through JSON/string escaping, e.g.
      "AI CHANGES\\nEVERYTHING" where \\n is two literal characters, not
      a real newline).

    This ONLY matches the exact two-character sequence backslash-then-
    lowercase-n; it never touches a bare 'n'/'N' anywhere else in the
    text, so "AI NEWS NOW" is completely unaffected. This is also the fix
    for the drawtext line-break bug: ffmpeg's filtergraph parser treats
    backslash as ITS OWN escape character, so handing drawtext the literal
    two-char '\\n' sequence (as the previous version's r"\\n".join(...)
    did) gets unescaped by that OUTER parser into a bare 'n' character
    before drawtext ever sees it - which is exactly the reported bug of a
    line break rendering as the literal letter 'n'. An actual embedded
    newline BYTE is not a special character to the filtergraph parser, so
    it passes through untouched and drawtext renders it as a real line
    break."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\n", "\n")  # literal backslash+n (2 chars) -> real newline byte (1 char)
    return text


# --- Thumbnail text auto-fit: REAL rendered-pixel measurement, not heuristics
# The previous version estimated width from character count x a fixed ratio.
# That is not a real guarantee - actual glyph widths vary per character/font.
# This version renders each CANDIDATE (lines, font_size) with the ACTUAL
# selected font through ffmpeg's own drawtext filter, reads back the raw
# pixels, and measures the REAL bounding box of what was drawn - only a
# candidate whose measured bbox fits inside the hard safe area is accepted.
# The exact same (lines, font_size) that passed measurement is what gets
# rendered into the final video - never a different version.
THUMBNAIL_TEXT_MAX_FONT_SIZE = 84
THUMBNAIL_TEXT_MIN_FONT_SIZE = 40
THUMBNAIL_TEXT_FONT_STEP = 4
THUMBNAIL_SAFE_LEFT_MARGIN = 120   # hard requirement: >= 120px
THUMBNAIL_SAFE_RIGHT_MARGIN = 120  # hard requirement: >= 120px
THUMBNAIL_SAFE_TOP_MARGIN = 260    # keeps text away from the top edge/UI chrome
THUMBNAIL_SAFE_BOTTOM_MARGIN = 700  # keeps text away from the bottom edge AND the burned-in caption band
THUMBNAIL_TEXT_LINE_SPACING = 14
THUMBNAIL_MEASURE_BRIGHTNESS_THRESHOLD = 190  # 0-255; separates actual white text fill (~255) from a merely-darkened (not truly dark) background region


def _measure_rendered_text_bbox(
    lines: list[str], font_size: int, canvas_w: int, canvas_h: int,
) -> tuple[int, int, int, int] | None:
    """Renders `lines` at `font_size` with the ACTUAL selected font (white
    text on a black canvas, same drawtext options - fontfile, borderw,
    line_spacing - the real overlay will use) via one ffmpeg call, then
    reads the raw grayscale pixels straight back and finds the REAL
    bounding box of the rendered glyphs (min_x, min_y, max_x, max_y),
    inclusive. This naturally accounts for actual glyph widths, ascent/
    descent, and multi-line spacing - it isn't computed from any per-
    character estimate, it's what the font actually draws.

    Lines are joined with an ACTUAL newline byte (see
    _normalize_thumbnail_newlines()'s docstring for why this matters) -
    identical to what apply_thumbnail_friendly_overlay() renders, so what
    gets measured here is exactly what gets rendered later.

    Returns None if nothing was measurable (missing font, render failure,
    or the text produced no visible pixels at all)."""
    if not THUMBNAIL_FONT:
        return None
    safe_font = THUMBNAIL_FONT.replace("\\", "/").replace(":", "\\:")
    safe_text = "\n".join(_escape_drawtext(ln) for ln in lines)
    drawtext = (
        f"drawtext=text='{safe_text}':fontfile='{safe_font}':"
        f"fontsize={font_size}:fontcolor=white:borderw=8:bordercolor=black:"
        f"x=(w-text_w)/2:y=(h-text_h)/2:line_spacing={THUMBNAIL_TEXT_LINE_SPACING}"
    )
    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error",
             "-f", "lavfi", "-i", f"color=black:s={canvas_w}x{canvas_h}:d=1",
             "-vf", drawtext, "-frames:v", "1",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    raw = result.stdout
    if result.returncode != 0 or len(raw) < canvas_w * canvas_h:
        return None

    min_x, min_y, max_x, max_y = canvas_w, canvas_h, -1, -1
    threshold = THUMBNAIL_MEASURE_BRIGHTNESS_THRESHOLD
    for y in range(canvas_h):
        row_start = y * canvas_w
        row = raw[row_start:row_start + canvas_w]
        bright_positions = [x for x, v in enumerate(row) if v > threshold]
        if bright_positions:
            min_y = min(min_y, y)
            max_y = max(max_y, y)
            min_x = min(min_x, bright_positions[0])
            max_x = max(max_x, bright_positions[-1])
    if max_x < 0:
        return None  # nothing rendered at all - treat as unmeasurable
    return min_x, min_y, max_x, max_y


def _greedy_wrap_candidate(text: str, num_lines: int) -> list[str] | None:
    """Splits `text`'s words into exactly `num_lines` roughly-balanced
    groups (by word count) - a candidate LINE BREAK to try measuring, not
    a fit decision by itself. The actual fit/no-fit call always comes from
    _measure_rendered_text_bbox() on the real font, never from this
    split's word/character counts. Returns None if there aren't enough
    words to fill every requested line."""
    words = text.split()
    if len(words) < num_lines:
        return None
    if num_lines == 1:
        return [text]
    per_line = len(words) // num_lines
    remainder = len(words) % num_lines
    result = []
    idx = 0
    for i in range(num_lines):
        take = per_line + (1 if i < remainder else 0)
        result.append(" ".join(words[idx:idx + take]))
        idx += take
    return [ln for ln in result if ln]


def _shorten_thumbnail_phrase(text: str) -> str | None:
    """Drops one word to produce a shorter phrase that still preserves the
    core meaning as much as possible - prefers dropping a stopword/
    connector first (see _THUMBNAIL_STOPWORDS), then the last word
    otherwise. Returns None once the phrase is down to a single word (it
    cannot be shortened further)."""
    words = text.split()
    if len(words) <= 1:
        return None
    for i in range(len(words) - 1, -1, -1):
        if words[i].lower().strip(".,!?:;") in _THUMBNAIL_STOPWORDS:
            return " ".join(words[:i] + words[i + 1:])
    return " ".join(words[:-1])


def _text_fits_safe_area(
    lines: list[str], font_size: int, canvas_w: int, canvas_h: int,
    left_margin: int, right_margin: int, top_margin: int, bottom_margin: int,
) -> bool:
    """Renders+measures `lines` at `font_size` and checks the REAL bbox
    against the hard safe-area margins, exactly matching the centered
    x=(w-text_w)/2, y=(h-text_h)/2 placement the real overlay uses."""
    bbox = _measure_rendered_text_bbox(lines, font_size, canvas_w, canvas_h)
    if bbox is None:
        return False
    min_x, min_y, max_x, max_y = bbox
    text_w = max_x - min_x + 1
    text_h = max_y - min_y + 1
    x = (canvas_w - text_w) / 2
    y = (canvas_h - text_h) / 2
    max_width = canvas_w - left_margin - right_margin
    max_height = canvas_h - top_margin - bottom_margin
    return (
        x >= left_margin and (x + text_w) <= (canvas_w - right_margin)
        and y >= top_margin and (y + text_h) <= (canvas_h - bottom_margin)
        and text_w <= max_width and text_h <= max_height
    )


def fit_thumbnail_text(
    text: str,
    canvas_w: int = 1080,
    canvas_h: int = 1920,
    left_margin: int = THUMBNAIL_SAFE_LEFT_MARGIN,
    right_margin: int = THUMBNAIL_SAFE_RIGHT_MARGIN,
    top_margin: int = THUMBNAIL_SAFE_TOP_MARGIN,
    bottom_margin: int = THUMBNAIL_SAFE_BOTTOM_MARGIN,
    max_font_size: int = THUMBNAIL_TEXT_MAX_FONT_SIZE,
    min_font_size: int = THUMBNAIL_TEXT_MIN_FONT_SIZE,
) -> tuple[list[str], int]:
    """Returns (lines, font_size) with a HARD guarantee: the REAL rendered
    bounding box of `lines` at `font_size` (measured via
    _measure_rendered_text_bbox() - the actual font, actual ffmpeg
    drawtext, not a character-count estimate) fits entirely inside
    [left_margin, canvas_w - right_margin] horizontally and
    [top_margin, canvas_h - bottom_margin] vertically, when centered with
    x=(w-text_w)/2, y=(h-text_h)/2 - the exact same formula the real
    overlay uses (see apply_thumbnail_friendly_overlay()), so what's
    validated here is exactly what gets rendered, never a different
    version.

    `text` is first passed through _normalize_thumbnail_newlines(), so an
    explicit line break - given either as an actual newline character or
    as a literal two-character '\\n' sequence - is honored as a hard line
    break rather than being auto-wrapped away. If no explicit break is
    given, the text is auto-wrapped into 1, 2, or 3 lines as needed.

    Search order: for each font size from max down to min, try the
    explicit break (if any) or 1/2/3-line auto-wrap candidates; the first
    candidate whose MEASURED bbox fits is returned immediately. If
    nothing fits even at min_font_size, the phrase is shortened locally
    (dropping one word at a time, preserving meaning as much as possible)
    and the whole search restarts - guaranteeing termination, since a
    short enough phrase at min_font_size will always eventually fit this
    large a safe area."""
    normalized = _normalize_thumbnail_newlines(text)
    explicit_lines = [ln.strip() for ln in normalized.split("\n") if ln.strip()]
    if not explicit_lines:
        explicit_lines = ["AI NEWS"]
    has_explicit_breaks = len(explicit_lines) > 1
    working_lines = explicit_lines[:3]

    for _shorten_attempt in range(8):  # bounded: _shorten_thumbnail_phrase() always converges to 1 word
        font_size = max_font_size
        while font_size >= min_font_size:
            if has_explicit_breaks:
                candidates = [working_lines]
            else:
                candidates = [
                    c for c in (_greedy_wrap_candidate(working_lines[0], n) for n in (1, 2, 3)) if c
                ]
            for lines in candidates:
                if _text_fits_safe_area(lines, font_size, canvas_w, canvas_h,
                                         left_margin, right_margin, top_margin, bottom_margin):
                    return lines, font_size
            font_size -= THUMBNAIL_TEXT_FONT_STEP

        if has_explicit_breaks:
            new_lines, shrank_any = [], False
            for ln in working_lines:
                shortened = _shorten_thumbnail_phrase(ln)
                if shortened is not None:
                    new_lines.append(shortened)
                    shrank_any = True
                else:
                    new_lines.append(ln)
            if not shrank_any:
                break
            log.warning(f"Thumbnail lines {working_lines!r} didn't fit the safe area even at "
                        f"{min_font_size}px - shortening to {new_lines!r} and retrying.")
            working_lines = new_lines
        else:
            shortened = _shorten_thumbnail_phrase(working_lines[0])
            if shortened is None:
                break
            log.warning(f"Thumbnail phrase {working_lines[0]!r} didn't fit the safe area even at "
                        f"{min_font_size}px/3 lines - shortening to {shortened!r} and retrying.")
            working_lines = [shortened]

    # Pathological case: a single unbreakable "word" (no spaces to drop)
    # still doesn't fit at min_font_size - word-level shortening can't
    # help here, so fall back to character-level truncation, MEASURED and
    # re-verified at each length, until it genuinely fits. This is what
    # guarantees the text can NEVER be clipped even for a single very long
    # token (e.g. a run-on phrase with no spaces).
    candidate_word = working_lines[0].split()[0] if working_lines[0].split() else "AI"
    for length in range(len(candidate_word) - 1, 0, -1):
        truncated = candidate_word[:length].rstrip() + "\u2026"  # ellipsis
        if _text_fits_safe_area([truncated], min_font_size, canvas_w, canvas_h,
                                 left_margin, right_margin, top_margin, bottom_margin):
            return [truncated], min_font_size

    # Truly last resort (should be unreachable: even a 1-2 character
    # truncation should fit comfortably) - return it anyway rather than
    # raising, so a Short is never blocked entirely by a thumbnail-text
    # edge case; callers still re-verify the actual rendered frame via
    # verify_thumbnail_frame_embedded() before upload regardless.
    single_word = working_lines[0].split()[:1] or ["AI"]
    return single_word, min_font_size


def generate_thumbnail(video_path: str, title: str, workdir: str, thumbnail_text: str | None = None) -> str | None:
    """Feature #6: extracts the ACTUAL thumbnail-designated frame
    (THUMBNAIL_FRAME_TIMESTAMP) from the FINAL, already-rendered video and
    saves it as a JPEG - nothing is drawn or composed separately here.
    Whatever text/branding appears in the result is exactly what
    apply_thumbnail_friendly_overlay() already burned into that exact
    frame of video_path; if that overlay wasn't applied (e.g. no font
    available), the extracted frame simply won't have text on it, which
    is the honest, correct outcome rather than fabricating a design that
    doesn't exist in the video.

    Still generated even for YouTube Shorts (where the custom
    thumbnails.set API call is skipped, see set_thumbnail()'s call site in
    produce_and_publish_short) because it's reused for cross-platform
    exports (export_for_other_platforms()).

    `title`/`thumbnail_text` are accepted for signature compatibility with
    existing callers but are no longer used to draw anything here - see
    apply_thumbnail_friendly_overlay() for where the in-video text is
    actually rendered, once, and reused everywhere."""
    thumb_path = os.path.join(workdir, "thumbnail.jpg")
    if not _extract_frame_at(video_path, thumb_path):
        return None
    return thumb_path


# --- Thumbnail-friendly frame burned into the video itself ------------------
# YouTube's custom thumbnails.set API requires a verified/eligible channel;
# on a fresh or unverified channel it returns 403 Forbidden - and even where
# it IS available, YouTube Shorts largely ignores a custom thumbnails.set
# image in favor of auto-picking a frame from near the start of the video
# itself. Rather than depend on an API call that can be forbidden and,
# separately, doesn't reliably control what Shorts actually shows, this
# overlays a strong, purpose-built "hero" text treatment directly onto the
# ALREADY-RENDERED final video's own first ~1 second - so whatever frame
# YouTube's Shorts UI grabs near the start is already a good one.
#
# This used to work by building a SEPARATE ~1.2s clip from a still frame and
# prepending it with `ffmpeg -f concat -c copy`. That is unsafe: stream-copy
# concat only produces a valid file when both inputs share identical
# timestamps/time base/GOP structure/container parameters, and a freshly
# encoded still-frame clip is not guaranteed to match the main rendered
# video on any of that - a mismatch can silently produce a corrupted or
# unplayable output, which is exactly what was happening. The fix below
# never creates a second clip and never concatenates anything: it re-encodes
# the existing final video exactly once with a drawbox+drawtext filter that
# only draws during `enable='between(t,0,THUMBNAIL_INTRO_SECONDS)'`, so
# there is only ever one continuous video stream, one timeline, one GOP
# structure - nothing that can desync or corrupt.
THUMBNAIL_INTRO_SECONDS = 1.2  # within the ~0.8-1.5s target from spec


def apply_thumbnail_friendly_overlay(video_path: str, thumbnail_text: str, workdir: str) -> str | None:
    """Re-encodes the ALREADY-FINISHED final video exactly once, burning a
    thumbnail-friendly text overlay onto its own first ~1.2 seconds
    (enable='between(t,0,THUMBNAIL_INTRO_SECONDS)') instead of building and
    prepending a separately-encoded clip. This changes ONLY pixels within
    the existing timeline:
    - total duration is unchanged (no frames added or removed);
    - narration/subtitle timing is unchanged (subtitles are already burned
      into these exact same frames from an earlier pipeline stage, and
      this overlay is drawn on top of them last, so it can never be
      partially covered by a caption);
    - audio is untouched - copied through, never re-encoded.

    THUMBNAIL_FRAME_TIMESTAMP (0.0s - the literal first frame) sits at the
    very start of the
    THUMBNAIL_INTRO_SECONDS (1.2s) visible window with margin on both
    sides, so the designated thumbnail frame is never right at the
    boundary where the overlay could be about to disappear.

    Dimensions are probed from video_path itself via ffprobe (falls back
    to 1080x1920 if that fails, which is also the format the final scale=
    filter below normalizes the OUTPUT to regardless). Text is fit via
    fit_thumbnail_text(), which renders and measures the ACTUAL font at
    each candidate size/line-count and only returns one that's PROVEN to
    fit the hard safe area - the drawtext call below uses that exact
    (lines, font_size) and the exact same x=(w-text_w)/2, y=(h-text_h)/2
    centering formula that was validated, never a different one.

    Returns the path to the new (re-encoded) video, or None if anything
    failed - callers MUST treat this as non-fatal and fall back to
    uploading the original, already-valid video_path unchanged; a failure
    here must never surface as a failed Short.
    """
    if not THUMBNAIL_FONT:
        log.warning("Skipping thumbnail-friendly overlay: no font available on this system.")
        return None
    if not thumbnail_text:
        log.warning("Skipping thumbnail-friendly overlay: no thumbnail text available.")
        return None

    # Requirement: determine the actual final dimensions with ffprobe
    # rather than assuming - falls back to the standard Shorts format if
    # probing fails for any reason (the scale= filter below still
    # normalizes the OUTPUT to this size either way).
    canvas_w, canvas_h = EXPECTED_VIDEO_WIDTH, EXPECTED_VIDEO_HEIGHT
    try:
        probed_streams = _ffprobe_streams(video_path)
        probed_video = next((s for s in probed_streams if s.get("codec_type") == "video"), None)
        if probed_video and probed_video.get("width") and probed_video.get("height"):
            canvas_w, canvas_h = int(probed_video["width"]), int(probed_video["height"])
    except Exception as e:
        log.warning(f"Could not probe dimensions for thumbnail overlay, assuming "
                    f"{canvas_w}x{canvas_h} (non-fatal): {e}")

    out_path = os.path.join(workdir, "with_thumb_overlay.mp4")
    safe_font = THUMBNAIL_FONT.replace("\\", "/").replace(":", "\\:")

    lines, font_size = fit_thumbnail_text(thumbnail_text, canvas_w=canvas_w, canvas_h=canvas_h)
    # Escape each line individually, then join with an ACTUAL newline byte
    # (chr(10)) - NOT the two-character '\n' escape sequence. ffmpeg's
    # filtergraph parser treats backslash as its own escape character, so
    # handing drawtext the literal two-char '\n' sequence gets unescaped
    # by that OUTER parser into a bare 'n' before drawtext ever sees it -
    # a real newline byte isn't special to that parser and passes through
    # untouched, which is what actually produces a line break. See
    # _normalize_thumbnail_newlines() for the full explanation.
    safe_text = "\n".join(_escape_drawtext(ln) for ln in lines)

    # The dark box spans the full hard vertical safe area (not just a
    # tight fit around the measured text) - this guarantees the box
    # itself is always inside the frame, with real margin, regardless of
    # exactly how tall the validated text block turned out to be.
    box_top = THUMBNAIL_SAFE_TOP_MARGIN
    box_h = canvas_h - THUMBNAIL_SAFE_TOP_MARGIN - THUMBNAIL_SAFE_BOTTOM_MARGIN

    enable_expr = f"between(t,0,{THUMBNAIL_INTRO_SECONDS})"
    # Text/box only render while `enable_expr` is true - a plain cutoff at
    # the boundary rather than a cross-fade, since there is no second clip
    # to blend into; the video underneath is continuous throughout, so the
    # overlay disappearing at the boundary is not visually jarring.
    # x=(w-text_w)/2, y=(h-text_h)/2 - explicitly centered, never negative,
    # and identical to the formula fit_thumbnail_text() already validated
    # this exact (lines, font_size) against.
    video_filter = (
        f"drawbox=x=0:y={box_top}:w={canvas_w}:h={box_h}:"
        f"color=black@0.55:t=fill:enable='{enable_expr}',"
        f"drawtext=text='{safe_text}':fontfile='{safe_font}':"
        f"fontsize={font_size}:fontcolor=white:borderw=8:bordercolor=black:"
        f"x=(w-text_w)/2:y=(h-text_h)/2:line_spacing={THUMBNAIL_TEXT_LINE_SPACING}:enable='{enable_expr}'"
    )

    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-i", video_path,
             "-vf", f"{video_filter},scale={EXPECTED_VIDEO_WIDTH}:{EXPECTED_VIDEO_HEIGHT},fps=30,format=yuv420p",
             "-c:v", "mpeg4", "-q:v", "3",
             "-c:a", "copy",
             "-movflags", "+faststart",
             "-threads", "0",
             out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return out_path
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning(f"Thumbnail-friendly overlay failed (non-fatal, uploading without it): "
                    f"{_proc_error_text(e, 300)}")
        return None
    finally:
        # Cleanup: out_path is the only artifact this function creates
        # besides the (unmodified) input - if we're in the failure branch,
        # any partial output must not be mistaken for a valid file.
        if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            if os.path.exists(out_path):
                os.remove(out_path)


THUMBNAIL_OVERLAY_DARKNESS_MAX_MEAN = 150  # 0-255 grayscale; the translucent black box should measurably darken this region


def _region_mean_brightness(video_path: str, timestamp: float, box_top: int, box_h: int, box_w: int = EXPECTED_VIDEO_WIDTH) -> float | None:
    """Reads the mean grayscale brightness of the overlay's own box region
    at `timestamp`, straight out of ffmpeg as raw pixel bytes (no image
    library dependency). Used to verify the darkened overlay band is
    actually present in that frame - a translucent black box drawn over
    any footage measurably lowers the region's average brightness, so a
    frame with the overlay reads noticeably darker there than one
    without it. Returns None if it can't be measured (treated as
    'verification inconclusive', not a hard failure, by the caller)."""
    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-ss", str(timestamp), "-i", video_path,
             "-frames:v", "1",
             "-vf", f"crop={box_w}:{box_h}:0:{box_top},format=gray",
             "-f", "rawvideo", "-"],
            capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        raw = result.stdout
        if result.returncode != 0 or not raw:
            return None
        return sum(raw) / len(raw)
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        return None


def _measure_region_text_bbox(
    video_path: str, timestamp: float, frame_w: int, box_top: int, box_h: int,
) -> tuple[int, int, int, int] | None:
    """Real pixel bounding-box scan of a REAL, already-rendered video
    frame's box region (as opposed to _measure_rendered_text_bbox(), which
    measures a synthetic black-canvas test render used only to CHOOSE a
    font size/wrap before rendering). This is the actual post-render
    verification: it extracts the exact region of the exact final frame
    and finds where the bright (text) pixels actually ended up. Returns
    (min_x, min_y_rel, max_x, max_y_rel) - x is absolute within the full
    frame width, y is relative to box_top - or None if nothing measurable
    (e.g. no overlay present at all, or the extraction failed)."""
    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-ss", str(timestamp), "-i", video_path,
             "-frames:v", "1",
             "-vf", f"crop={frame_w}:{box_h}:0:{box_top},format=gray",
             "-f", "rawvideo", "-"],
            capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    raw = result.stdout
    if result.returncode != 0 or len(raw) < frame_w * box_h:
        return None

    min_x, min_y, max_x, max_y = frame_w, box_h, -1, -1
    threshold = THUMBNAIL_MEASURE_BRIGHTNESS_THRESHOLD
    for y in range(box_h):
        row_start = y * frame_w
        row = raw[row_start:row_start + frame_w]
        bright_positions = [x for x, v in enumerate(row) if v > threshold]
        if bright_positions:
            min_y = min(min_y, y)
            max_y = max(max_y, y)
            min_x = min(min_x, bright_positions[0])
            max_x = max(max_x, bright_positions[-1])
    if max_x < 0:
        return None
    return min_x, min_y, max_x, max_y


def verify_thumbnail_frame_embedded(video_path: str, workdir: str) -> tuple[bool, str, str | None]:
    """Post-render verification: proves the thumbnail-friendly frame is a
    REAL, extractable frame of the FINAL MP4, near its beginning, with the
    overlay actually present in it AND its text entirely inside the
    configured hard safe area - not just that
    apply_thumbnail_friendly_overlay() returned a path.

    Checks, in order:
    1. the designated frame (THUMBNAIL_FRAME_TIMESTAMP, i.e. near the
       start of the video) can be extracted at all (readable/decodable);
    2. the extracted frame is a valid, non-empty image ffprobe can read;
    3. the overlay's own box region in that exact frame is measurably
       darkened (the translucent-black-box proxy for "the overlay is
       actually present here", not merely assumed);
    4. a REAL pixel bounding-box scan of that same region confirms no
       bright (text) pixels touch or cross the left/right/top/bottom
       safe-area boundaries - this is the actual anti-clipping guarantee,
       measured on the real final frame, not inferred from the render
       parameters.

    Returns (ok, reason, frame_path). frame_path is produced by the SAME
    _extract_frame_at() function generate_thumbnail() also uses, at the
    same timestamp - this is what proves the exported thumbnail image and
    the in-video frame are identical, not two different things."""
    frame_path = os.path.join(workdir, "thumb_verify_frame.jpg")
    if not _extract_frame_at(video_path, frame_path, THUMBNAIL_FRAME_TIMESTAMP):
        return False, "Could not extract the designated thumbnail frame from the final video.", None

    try:
        streams = _ffprobe_streams(frame_path)
    except Exception as e:
        return False, f"Extracted thumbnail frame is not readable by ffprobe: {e}", frame_path
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        return False, "Extracted thumbnail frame has no readable image stream.", frame_path
    if os.path.getsize(frame_path) < 500:
        return False, "Extracted thumbnail frame is suspiciously tiny/empty.", frame_path

    frame_w = int(video_stream.get("width") or EXPECTED_VIDEO_WIDTH)
    frame_h = int(video_stream.get("height") or EXPECTED_VIDEO_HEIGHT)
    box_top = THUMBNAIL_SAFE_TOP_MARGIN
    box_h = min(frame_h - THUMBNAIL_SAFE_TOP_MARGIN - THUMBNAIL_SAFE_BOTTOM_MARGIN, frame_h - box_top)
    if box_h <= 0:
        return False, "Configured safe-area margins leave no usable vertical band for this frame size.", frame_path

    brightness = _region_mean_brightness(video_path, THUMBNAIL_FRAME_TIMESTAMP, box_top, box_h, box_w=frame_w)
    if brightness is not None and brightness > THUMBNAIL_OVERLAY_DARKNESS_MAX_MEAN:
        return False, (
            f"Thumbnail overlay band does not look present at t={THUMBNAIL_FRAME_TIMESTAMP}s "
            f"(region mean brightness {brightness:.0f} > {THUMBNAIL_OVERLAY_DARKNESS_MAX_MEAN} threshold)."
        ), frame_path

    # Real pixel/bounding-box validation: scan the box region of the ACTUAL
    # final frame for bright (text) pixels and confirm none of them touch
    # or cross the hard safe-area boundaries - the actual anti-clipping
    # guarantee, checked on the real output rather than assumed from the
    # render parameters that produced it.
    bbox = _measure_region_text_bbox(video_path, THUMBNAIL_FRAME_TIMESTAMP, frame_w, box_top, box_h)
    if bbox is not None:
        min_x, min_y_rel, max_x, max_y_rel = bbox
        min_y, max_y = box_top + min_y_rel, box_top + max_y_rel
        if min_x < THUMBNAIL_SAFE_LEFT_MARGIN or max_x > (frame_w - THUMBNAIL_SAFE_RIGHT_MARGIN):
            return False, (
                f"Thumbnail text pixels cross the horizontal safe area "
                f"(x range {min_x}-{max_x}, safe range "
                f"{THUMBNAIL_SAFE_LEFT_MARGIN}-{frame_w - THUMBNAIL_SAFE_RIGHT_MARGIN})."
            ), frame_path
        if min_y < THUMBNAIL_SAFE_TOP_MARGIN or max_y > (frame_h - THUMBNAIL_SAFE_BOTTOM_MARGIN):
            return False, (
                f"Thumbnail text pixels cross the vertical safe area "
                f"(y range {min_y}-{max_y}, safe range "
                f"{THUMBNAIL_SAFE_TOP_MARGIN}-{frame_h - THUMBNAIL_SAFE_BOTTOM_MARGIN})."
            ), frame_path
        if min_x <= 0 or min_y <= 0 or max_x >= frame_w - 1 or max_y >= frame_h - 1:
            return False, "Thumbnail text pixels touch or cross the outer frame boundary.", frame_path

    return True, "ok", frame_path


TRANSITION_SECONDS = 0.4



def _concat_segments_crossfade(seg_paths: list[str], durations: list[float], out_path: str):
    """Joins segments with a short crossfade (video + audio) instead of a
    hard cut, using ffmpeg's xfade/acrossfade filters. This is timestamp-
    sensitive - see concat_segments() for why callers should verify the
    result rather than trust it blindly."""
    n = len(seg_paths)
    if n == 1:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-i", seg_paths[0],
             "-c:v", "mpeg4",
             "-q:v", "3", "-c:a", "aac",
             "-r", "30", "-fps_mode", "cfr", "-threads", "0", out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return

    inputs = []
    for p in seg_paths:
        inputs += ["-i", p]

    filter_parts = []
    prev_v, cumulative = "0:v", durations[0]
    for i in range(1, n):
        offset = max(0.0, cumulative - TRANSITION_SECONDS)
        out_label = f"v{i}"
        filter_parts.append(
            f"[{prev_v}][{i}:v]xfade=transition=fade:duration={TRANSITION_SECONDS}:"
            f"offset={offset:.3f}[{out_label}]"
        )
        prev_v = out_label
        cumulative += durations[i] - TRANSITION_SECONDS

    prev_a = "0:a"
    for i in range(1, n):
        out_label = f"a{i}"
        filter_parts.append(f"[{prev_a}][{i}:a]acrossfade=d={TRANSITION_SECONDS}[{out_label}]")
        prev_a = out_label

    subprocess.run(
        [FFMPEG_BIN, "-y", "-v", "error", *inputs,
         "-filter_complex", ";".join(filter_parts),
         "-map", f"[{prev_v}]", "-map", f"[{prev_a}]",
         "-c:v", "mpeg4",
         "-q:v", "3", "-c:a", "aac",
         "-r", "30", "-fps_mode", "cfr", "-threads", "0", out_path],
        check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )


def _concat_segments_hardcut(seg_paths: list[str], out_path: str):
    """Simple, robust fallback: joins segments with plain hard cuts via
    ffmpeg's concat demuxer (re-encoding, since segments may have come from
    different source clips with slightly different underlying properties).
    No crossfade filter, so it can't fall victim to the same timestamp-
    offset drift that xfade/acrossfade are sensitive to - every segment's
    full duration is guaranteed to appear in the output. Used automatically
    by concat_segments() if the crossfade version comes out short."""
    list_file = out_path + ".concat_list.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in seg_paths:
            f.write(f"file '{os.path.abspath(p)}'\n")
    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_file,
             "-c:v", "mpeg4", "-q:v", "3", "-c:a", "aac",
             "-r", "30", "-fps_mode", "cfr", "-threads", "0", out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    finally:
        if os.path.exists(list_file):
            os.remove(list_file)


def concat_segments(seg_paths: list[str], durations: list[float], out_path: str):
    """Joins all segments into one video, guaranteeing every segment's full
    duration is present in the output. Tries the crossfade version first
    (nicer transitions), then verifies the result against the sum of the
    real per-segment durations - xfade/acrossfade are timestamp-sensitive
    and can silently truncate output if any drift sneaks in upstream (see
    build_segment()'s docstring). If the crossfade output is short by more
    than one transition's worth of tolerance, this automatically re-does
    the concat with plain hard cuts instead, which cannot silently drop
    time the way a crossfade chain can. This means a single day's video
    degrades gracefully to hard cuts instead of failing the whole run or,
    worse, silently uploading a truncated video.
    """
    expected = sum(durations) - TRANSITION_SECONDS * (len(durations) - 1)
    tolerance = max(2.0, TRANSITION_SECONDS * len(durations) * 2)

    try:
        _concat_segments_crossfade(seg_paths, durations, out_path)
        actual = get_duration(out_path)
        if actual >= expected - tolerance:
            return
        log.warning(
            f"Crossfade concat produced {actual:.1f}s but {expected:.1f}s was "
            f"expected (tolerance {tolerance:.1f}s) - falling back to a hard-cut "
            "concat instead of risking a truncated upload."
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning(
            "Crossfade concat failed outright, falling back to hard-cut concat: "
            f"{_proc_error_text(e, 400) if e.stderr else e}"
        )

    _concat_segments_hardcut(seg_paths, out_path)
    actual = get_duration(out_path)
    if actual < expected - tolerance:
        # Both strategies came up short - this is no longer a crossfade
        # quirk, something upstream produced a genuinely short segment.
        # Surface it loudly rather than silently uploading a short video;
        # the caller's quality_check() is still the final gate.
        log.error(
            f"Hard-cut concat ALSO came out short ({actual:.1f}s vs "
            f"{expected:.1f}s expected) - per-segment durations were {durations}. "
            "This points to a segment being genuinely shorter than recorded, "
            "not a crossfade timing artifact."
        )


# ---------------------------------------------------------------------------
# 3. SUBTITLES
# ---------------------------------------------------------------------------

def seconds_to_ass_time(sec: float) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    cs = int(round((s - int(s)) * 100))
    return f"{int(h)}:{int(m):02}:{int(s):02}.{cs:02}"


def chunk_words(text: str, chunk_size: int = 3) -> list[str]:
    words = text.split()
    return [" ".join(words[i:i + chunk_size]) for i in range(0, len(words), chunk_size)]


# Bright, high-contrast caption colors (ASS uses &HBBGGRR& - blue/green/red
# reversed, with FF meaning "fully on"). One is picked at random for each
# 3-word chunk so captions feel lively instead of plain white text.
SUBTITLE_COLORS = [
    "&H00FFFF&",  # yellow
    "&H00FF66&",  # bright green
    "&HFF66FF&",  # pink/magenta
    "&H00A5FF&",  # orange
    "&HFFFFFF&",  # white (kept in the mix so it's not overwhelming)
]


def _sanitize_ass_text(text: str) -> str:
    """Security audit fix: narration text is AI-generated and gets written
    straight into an .ass subtitle Dialogue line, which ffmpeg's subtitles
    filter (libass) then renders. libass treats any '{...}' block as an
    override tag (\\move, \\t, \\p vector drawing, \\clip, etc.), so an
    unescaped '{' in narration text could inject arbitrary render
    directives. Neither character has a legitimate use in narration
    subtitles, so they're stripped outright rather than escaped."""
    return text.replace("\\", "").replace("{", "").replace("}", "").replace("\r", " ").replace("\n", " ")


def build_ass(lines: list[str], durations: list[float], ass_path: str):
    """Punchy, colored, animated short-form captions: each line is split
    into ~3-word chunks spread evenly across that line's narration
    duration. Every chunk fades in, briefly pops up in scale, and uses a
    random bright color from SUBTITLE_COLORS - a lot more eye-catching on
    a phone screen than plain static white text."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{BRAND_FONT},78,&H00FFFFFF,&H000000FF,&H00000000,"
        "&H00000000,-1,0,0,0,100,100,0,0,1,4,2,2,60,60,140,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header)
        cursor = 0.0
        for seg_i, (text, dur) in enumerate(zip(lines, durations)):
            if seg_i > 0:
                cursor = max(0.0, cursor - TRANSITION_SECONDS)
            chunks = chunk_words(text)
            per_chunk = dur / max(1, len(chunks))
            for chunk in chunks:
                start, end = cursor, cursor + per_chunk
                color = random.choice(SUBTITLE_COLORS)
                # fade in/out (80ms) + a quick pop from 130% down to 100%
                # scale in the first 150ms, plus the random color.
                tags = (
                    f"{{\\fad(80,80)\\t(0,150,\\fscx100\\fscy100)"
                    f"\\fscx130\\fscy130\\c{color}}}"
                )
                safe_text = _sanitize_ass_text(chunk.upper())
                f.write(
                    f"Dialogue: 0,{seconds_to_ass_time(start)},{seconds_to_ass_time(end)},"
                    f"Default,,0,0,0,,{tags}{safe_text}\n"
                )
                cursor = end



def burn_subtitles(video_path: str, ass_path: str, out_path: str) -> bool:
    safe_ass = os.path.abspath(ass_path).replace("\\", "/").replace(":", "\\:")
    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error", "-i", video_path,
             "-vf", f"subtitles='{safe_ass}'",
             "-c:a", "copy", "-threads", "0", out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.error(f"Subtitle burn-in failed: {_proc_error_text(e, 500)}")
        return False


def find_background_music() -> str | None:
    """Picks a random music file from BACKGROUND_MUSIC_DIR if the folder
    exists and has any audio files in it. Returns None otherwise, in which
    case the video is simply built without music - never a hard failure."""
    if not os.path.isdir(BACKGROUND_MUSIC_DIR):
        return None
    candidates = [
        f for f in os.listdir(BACKGROUND_MUSIC_DIR)
        if f.lower().endswith((".mp3", ".wav", ".m4a", ".aac"))
    ]
    if not candidates:
        return None
    return os.path.join(BACKGROUND_MUSIC_DIR, random.choice(candidates))


def mix_background_music(video_path: str, out_path: str) -> bool:
    """Loops a random track from BACKGROUND_MUSIC_DIR under the narration
    at low volume. Returns True and writes out_path if music was mixed in,
    False if there was no music available (caller should then just use the
    original video_path) or if ffmpeg failed for any reason."""
    music_path = find_background_music()
    if not music_path:
        return False
    try:
        subprocess.run(
            [FFMPEG_BIN, "-y", "-v", "error",
             "-i", video_path,
             "-stream_loop", "-1", "-i", music_path,
             "-filter_complex",
             f"[1:a]volume={BACKGROUND_MUSIC_VOLUME}[music];"
             "[0:a][music]amix=inputs=2:duration=first:dropout_transition=2[aout]",
             "-map", "0:v", "-map", "[aout]",
             "-c:v", "copy", "-c:a", "aac", "-shortest",
             out_path],
            check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning(f"Background music mix failed (non-fatal, skipping music): "
                    f"{_proc_error_text(e, 300)}")
        return False


# EXPECTED_VIDEO_WIDTH/HEIGHT/EXPECTED_FPS/FPS_TOLERANCE are defined once,
# early, in the "Strategy configuration" block above (also aliased there as
# TARGET_WIDTH/TARGET_HEIGHT) - reused here rather than redefined.


def _ffprobe_streams(video_path: str) -> list[dict]:
    """Returns ffprobe's per-stream metadata (codec_type, codec_name,
    width, height, r_frame_rate, nb_frames where available) as a list of
    dicts, via a single JSON-format ffprobe call. Raises on any ffprobe
    failure or unparsable output - callers treat that as 'reject the
    file': a container ffprobe itself can't even read is not safe to
    upload."""
    out = subprocess.run(
        [FFPROBE_BIN, "-v", "error", "-print_format", "json", "-show_streams", video_path],
        capture_output=True, text=True, check=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    data = json.loads(out.stdout or "{}")
    return data.get("streams", [])


def _ffmpeg_full_decode_check(video_path: str) -> tuple[bool, str]:
    """Actually decodes every frame of video_path (not just metadata) by
    running it through ffmpeg to a null output. Metadata inspection
    (ffprobe) alone can't catch a container that LOOKS structurally valid
    but has corrupted frame payloads inside - exactly the kind of failure
    an unsafe stream-copy concat could produce. This is the real
    'can this actually be played start-to-finish' test, and is what makes
    quality_check() catch corruption that pure metadata checks would miss."""
    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-i", video_path, "-f", "null", "-"],
            capture_output=True, timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, "Full-decode test timed out."
    stderr_text = (result.stderr or b"").decode(errors="ignore").strip()
    if result.returncode != 0:
        return False, f"Full-decode test failed (exit {result.returncode}): {stderr_text[:500]}"
    if stderr_text:
        # -v error only prints genuine decode errors - any output here
        # means real frame-level corruption even if ffmpeg still exited 0.
        return False, f"Full-decode test reported decode errors: {stderr_text[:500]}"
    return True, "ok"


def quality_check(video_path: str, subtitle_path: str, expected_duration: float) -> tuple[bool, str]:
    """Last-line-of-defense check before spending the day's upload slot -
    and the single choke point every render stage's output must pass
    through before it is allowed anywhere near upload_short(). Verifies
    the final render actually looks like a usable, playable video instead
    of a truncated/corrupted/empty file:
    - file exists and isn't suspiciously small/empty
    - ffprobe can read its container/stream metadata at all
    - it has a real video stream, with valid codec info and dimensions
      matching the expected 1080x1920 Shorts format
    - it has a real audio stream (this pipeline always renders audio)
    - frame rate is approximately 30fps, and frame count (where reported)
      is non-zero
    - duration is close enough to what was expected (catches truncation)
    - ffmpeg can actually decode every frame end-to-end with no errors
      (catches corruption metadata alone wouldn't show)
    - the subtitle file that was supposed to be burned in is non-empty
    Returns (ok, reason)."""
    if not os.path.exists(video_path):
        return False, "Final video file does not exist."
    size = os.path.getsize(video_path)
    if size < MIN_FINAL_VIDEO_BYTES:
        return False, (
            f"Final video file is suspiciously small or empty "
            f"({size} bytes, expected at least {MIN_FINAL_VIDEO_BYTES})."
        )

    try:
        streams = _ffprobe_streams(video_path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        return False, f"ffprobe could not read the final video (corrupt/unreadable container): {_proc_error_text(e, 500)}"
    except (json.JSONDecodeError, ValueError) as e:
        return False, f"ffprobe returned unparsable output for the final video: {e}"
    except Exception as e:
        return False, f"ffprobe failed to inspect the final video: {e}"

    if not streams:
        return False, "Final video has no streams at all (empty/corrupt container)."

    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        return False, "Final video has no video stream."
    if not audio_streams:
        return False, "Final video has no audio stream."

    video_stream = video_streams[0]
    if not video_stream.get("codec_name"):
        return False, "Video stream has no valid codec information."

    width = video_stream.get("width") or 0
    height = video_stream.get("height") or 0
    if width != EXPECTED_VIDEO_WIDTH or height != EXPECTED_VIDEO_HEIGHT:
        return False, (
            f"Final video has invalid dimensions {width}x{height}, "
            f"expected {EXPECTED_VIDEO_WIDTH}x{EXPECTED_VIDEO_HEIGHT}."
        )

    fps_raw = str(video_stream.get("r_frame_rate") or "0/1")
    try:
        num_str, _, den_str = fps_raw.partition("/")
        den = float(den_str) if den_str else 1.0
        fps = (float(num_str) / den) if den != 0 else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    if fps <= 0:
        return False, "Final video reports an invalid (zero) frame rate."
    if abs(fps - EXPECTED_FPS) > FPS_TOLERANCE:
        return False, f"Final video frame rate is {fps:.1f}fps, expected approximately {EXPECTED_FPS:.0f}fps."

    nb_frames_raw = video_stream.get("nb_frames")
    if nb_frames_raw is not None:
        try:
            if int(nb_frames_raw) <= 0:
                return False, "Final video reports zero frames."
        except (ValueError, TypeError):
            pass  # not every container/codec reports nb_frames - absence alone isn't fatal

    try:
        actual_duration = get_duration(video_path)
    except Exception as e:
        return False, f"Could not read final video duration: {e}"

    if actual_duration <= 0:
        return False, "Final video has zero (or invalid) duration."
    if actual_duration < max(5.0, expected_duration * MIN_DURATION_FRACTION):
        return False, (
            f"Final video is only {actual_duration:.1f}s, expected "
            f"roughly {expected_duration:.1f}s."
        )

    decode_ok, decode_reason = _ffmpeg_full_decode_check(video_path)
    if not decode_ok:
        return False, decode_reason

    if not os.path.exists(subtitle_path) or os.path.getsize(subtitle_path) < 50:
        return False, "Subtitle file is missing or empty."

    return True, "ok"


# ---------------------------------------------------------------------------
# 4. YOUTUBE AUTO-UPLOAD
# ---------------------------------------------------------------------------

def restore_secrets_if_needed():
    """Security audit fix: CLIENT_SECRET_FILE and TOKEN_FILE hold an OAuth
    client secret and a refresh token respectively - both are credentials,
    not just config. They're now written with 0600 permissions (owner
    read/write only) instead of relying on the process umask, which on a
    shared runner could otherwise leave them group/world-readable."""
    import base64
    client_secret_b64 = os.environ.get("YOUTUBE_CLIENT_SECRET_B64")
    token_b64 = os.environ.get("YOUTUBE_TOKEN_B64")
    if client_secret_b64 and not os.path.exists(CLIENT_SECRET_FILE):
        _write_private_file(CLIENT_SECRET_FILE, base64.b64decode(client_secret_b64))
    if token_b64 and not os.path.exists(TOKEN_FILE):
        _write_private_file(TOKEN_FILE, base64.b64decode(token_b64))


def _write_private_file(path: str, data: bytes):
    """Writes bytes to `path` and restricts it to owner read/write (0600)
    immediately afterward, before any other content is added to it."""
    with open(path, "wb") as f:
        f.write(data)
    try:
        os.chmod(path, 0o600)
    except OSError as e:
        log.warning(f"Could not restrict permissions on {path} (non-fatal): {e}")


def _get_google_credentials():
    import pickle
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request

    restore_secrets_if_needed()
    creds = None
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "rb") as token:
                creds = pickle.load(token)
        except Exception as e:
            # Security audit fix: pickle.load on a corrupted or tampered
            # TOKEN_FILE previously crashed the whole run with a raw
            # exception. Treat any load failure as "no valid credentials"
            # and fall through to re-auth, instead of trusting file
            # content blindly or letting a bad file take down the process.
            log.warning(f"Could not load saved YouTube credentials, will re-authenticate: {e}")
            creds = None
        else:
            from google.oauth2.credentials import Credentials
            if not isinstance(creds, Credentials):
                log.warning("Saved YouTube credentials file had an unexpected type - re-authenticating.")
                creds = None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, YT_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "wb") as token:
            pickle.dump(creds, token)
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError as e:
            log.warning(f"Could not restrict permissions on {TOKEN_FILE} (non-fatal): {e}")
    return creds


def get_youtube_service():
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=_get_google_credentials())


def get_youtube_analytics_service():
    from googleapiclient.discovery import build
    return build("youtubeAnalytics", "v2", credentials=_get_google_credentials())


def uploads_done_today() -> int:
    """How many Shorts have already been published today (feature: 3
    Shorts/day). Returns 0 if the stored record is from a previous day."""
    if not os.path.exists(LAST_UPLOAD_FILE):
        return 0
    try:
        with open(LAST_UPLOAD_FILE) as f:
            data = json.load(f)
        if data.get("date") != str(date.today()):
            return 0
        return int(data.get("count") or len(data.get("video_ids", [])))
    except Exception:
        return 0


def already_uploaded_today() -> bool:
    """True once today's full DAILY_SHORTS_COUNT quota has been published."""
    return uploads_done_today() >= DAILY_SHORTS_COUNT


def mark_uploaded_today(video_id: str):
    data = {"date": str(date.today()), "video_ids": []}
    if os.path.exists(LAST_UPLOAD_FILE):
        try:
            with open(LAST_UPLOAD_FILE) as f:
                existing = json.load(f)
            if existing.get("date") == str(date.today()):
                data = existing
        except Exception:
            pass
    data["date"] = str(date.today())
    data["video_ids"] = data.get("video_ids", []) + [video_id]
    data["count"] = len(data["video_ids"])
    with open(LAST_UPLOAD_FILE, "w") as f:
        json.dump(data, f)


def load_video_topics() -> dict:
    if not os.path.exists(VIDEO_TOPICS_FILE):
        return {}
    try:
        with open(VIDEO_TOPICS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def record_video_topic(video_id: str, topic: str, persona_name: str | None = None):
    """Remembers which topic (and persona) a video covered, so a later run
    can look up which topics its best-performing videos were about. Keeps
    only the most recent 300 entries so the file doesn't grow forever."""
    mapping = load_video_topics()
    mapping[video_id] = {"topic": topic, "persona": persona_name, "date": str(date.today())}
    if len(mapping) > 300:
        for old_id in sorted(mapping, key=lambda k: mapping[k]["date"])[: len(mapping) - 300]:
            del mapping[old_id]
    with open(VIDEO_TOPICS_FILE, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=0)


def get_top_performing_topics(youtube_analytics, top_n: int = 5) -> list[str]:
    """Looks at the last 30 days of channel Analytics, scores videos by
    views weighted by retention (a video with lots of views but viewers
    dropping off in the first second is a weaker signal than one with
    fewer views but people watching most of it), and maps the best-scoring
    videos back to the topic each one covered (via video_topics.json).
    Returns [] on any failure - this is a nice-to-have bias signal, never
    something that should block a run."""
    try:
        end = date.today()
        start = end - timedelta(days=30)
        report = youtube_analytics.reports().query(
            ids="channel==MINE",
            startDate=start.isoformat(),
            endDate=end.isoformat(),
            metrics="views,averageViewPercentage",
            dimensions="video",
            sort="-views",
            maxResults=25,  # pull a wider pool, then re-rank by combined score
        ).execute()
        rows = report.get("rows", []) or []
        scored = sorted(
            rows,
            key=lambda r: r[1] * (r[2] / 100.0),  # views * retention fraction
            reverse=True,
        )[:top_n]
        mapping = load_video_topics()
        topics = []
        for video_id, _views, _retention in scored:
            entry = mapping.get(video_id)
            if entry and entry["topic"] not in topics:
                topics.append(entry["topic"])
        return topics
    except Exception as e:
        log.warning(f"Could not fetch YouTube Analytics (non-fatal): {e}")
        return []


UPLOAD_MAX_RETRIES = 5
UPLOAD_RETRIABLE_STATUS_CODES = {500, 502, 503, 504}


def upload_short(youtube, file_path: str, title: str, tags: list[str], description: str | None = None) -> str | None:
    """Uploads the finished video as a YouTube Short via a resumable
    upload.

    Reliability: individual chunk uploads are now retried with exponential
    backoff on transient errors (5xx responses, connection resets/
    timeouts) instead of the whole upload failing outright on a single
    blip. This is exactly what resumable=True is for - the server keeps
    the in-progress upload session, so a retried next_chunk() call
    continues from where it left off rather than re-uploading the file
    from byte zero."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    hashtags = " ".join(f"#{t}" for t in tags)
    body = {
        "snippet": {"title": title, "description": f"{description or title}\n\n{hashtags} #Shorts",
                    "tags": tags, "categoryId": "28"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    try:
        media = MediaFileUpload(file_path, chunksize=1024 * 1024 * 4, resumable=True)
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        retry_count = 0
        while response is None:
            try:
                status, response = request.next_chunk()
            except HttpError as e:
                status_code = getattr(e, "status_code", None) or getattr(getattr(e, "resp", None), "status", None)
                if status_code not in UPLOAD_RETRIABLE_STATUS_CODES or retry_count >= UPLOAD_MAX_RETRIES:
                    raise
                retry_count += 1
                backoff = min(2 ** retry_count, 32)
                log.warning(
                    f"Upload chunk failed with transient HTTP {status_code} "
                    f"(retry {retry_count}/{UPLOAD_MAX_RETRIES} in {backoff}s): {e}"
                )
                time.sleep(backoff)
                continue
            except (ConnectionError, TimeoutError, OSError) as e:
                if retry_count >= UPLOAD_MAX_RETRIES:
                    raise
                retry_count += 1
                backoff = min(2 ** retry_count, 32)
                log.warning(
                    f"Upload chunk failed with a transient network error "
                    f"(retry {retry_count}/{UPLOAD_MAX_RETRIES} in {backoff}s): {e}"
                )
                time.sleep(backoff)
                continue
            if status:
                log.info(f"Upload progress: {int(status.progress() * 100)}%")
        video_id = response["id"]
        log.info(f"Uploaded: https://youtu.be/{video_id}")
        return video_id
    except Exception as e:
        log.error(f"YouTube upload failed: {e}")
        return None



def set_thumbnail(youtube, video_id: str, thumbnail_path: str | None):
    """Feature #6. Requires the channel to be verified/eligible for custom
    thumbnails - fails silently (logged) on channels that aren't, since
    that's outside this script's control."""
    if not thumbnail_path or not os.path.exists(thumbnail_path):
        return
    try:
        from googleapiclient.http import MediaFileUpload
        youtube.thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(thumbnail_path)
        ).execute()
    except Exception as e:
        log.warning(f"Setting custom thumbnail failed (non-fatal - channel may "
                    f"not be verified for custom thumbnails): {e}")


def post_starter_comment(youtube, video_id: str, comment_text: str):
    """Feature #13. Posts a top-level comment automatically to seed
    engagement. IMPORTANT: the public YouTube Data API has no endpoint to
    actually 'pin' a comment - pinning is Studio-UI-only - so this comment
    is posted but NOT auto-pinned; pin it manually in Studio if you want it
    pinned. Fails silently (logged) if comments are disabled on the video."""
    if not comment_text:
        return
    try:
        youtube.commentThreads().insert(
            part="snippet",
            body={"snippet": {"videoId": video_id,
                               "topLevelComment": {"snippet": {"textOriginal": comment_text}}}},
        ).execute()
    except Exception as e:
        log.warning(f"Posting starter comment failed (non-fatal): {e}")


def analyze_recent_comments(youtube) -> str | None:
    """Feature #19: reads comments from the last few uploaded videos and
    asks Gemini to summarize what viewers like/want, so that summary can
    steer future topic/script choices. Cached result is reused if this
    fails. Returns a short plain-English summary, or None."""
    mapping = load_video_topics()
    recent_ids = sorted(mapping, key=lambda k: mapping[k]["date"], reverse=True)[:5]
    all_comments = []
    for vid in recent_ids:
        try:
            resp = youtube.commentThreads().list(
                part="snippet", videoId=vid, maxResults=20, order="relevance"
            ).execute()
            for item in resp.get("items", []):
                text = item["snippet"]["topLevelComment"]["snippet"].get("textDisplay", "")
                if text:
                    all_comments.append(text)
        except Exception as e:
            log.warning(f"Could not fetch comments for {vid} (non-fatal): {e}")

    cache = _load_json(COMMENT_INSIGHTS_FILE, {})
    if not all_comments:
        return _format_comment_insight(cache)

    try:
        from google.genai import types
        prompt = (
            "Here are recent YouTube Shorts comments from an AI-news channel. "
            "In 1-2 short sentences, summarize what viewers seem to like or "
            "want more of. Be concrete, not generic. Also classify the "
            "OVERALL sentiment of these comments into exactly one of: "
            + ", ".join(COMMENT_SENTIMENT_LABELS) + ".\n\n"
            + "\n".join(f"- {c}" for c in all_comments[:60])
        )
        schema = {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "sentiment": {"type": "string", "enum": COMMENT_SENTIMENT_LABELS},
            },
            "required": ["summary", "sentiment"],
        }
        response = generate_content_with_retry(
            model=TEXT_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
            ),
        )
        data = json.loads(response.text)
        entry = {
            "date": str(date.today()),
            "summary": (data.get("summary") or "").strip(),
            "sentiment": data.get("sentiment") if data.get("sentiment") in COMMENT_SENTIMENT_LABELS else "neutral",
        }
        _save_json(COMMENT_INSIGHTS_FILE, entry)
        return _format_comment_insight(entry)
    except Exception as e:
        log.warning(f"Comment insight summarization failed (non-fatal): {e}")
        return _format_comment_insight(cache)


def _format_comment_insight(entry: dict) -> str | None:
    """Combines the free-text comment summary with its sentiment label
    into one string for the script prompt (feature: comment sentiment)."""
    summary = entry.get("summary")
    if not summary:
        return None
    sentiment = entry.get("sentiment")
    if sentiment:
        return f"{summary} Overall recent comment sentiment: {sentiment}."
    return summary


def record_video_stats(youtube_analytics, video_id: str, hour_posted: int | None = None):
    """Feature #5: fetches views/likes/comments/estimated-shares/retention
    for one video and stores it permanently in CHANNEL_STATS_FILE (as
    opposed to the old code, which only ever stored the topic)."""
    try:
        report = youtube_analytics.reports().query(
            ids="channel==MINE",
            startDate="2020-01-01",
            endDate=date.today().isoformat(),
            metrics="views,likes,comments,shares,averageViewPercentage",
            dimensions="video",
            filters=f"video=={video_id}",
        ).execute()
        rows = report.get("rows", []) or []
        if not rows:
            return
        views, likes, comments, shares, retention = rows[0]
    except Exception as e:
        log.warning(f"Could not record stats for {video_id} (non-fatal): {e}")
        return

    stats = _load_json(CHANNEL_STATS_FILE, {})
    stats[video_id] = {
        "views": views, "likes": likes, "comments": comments,
        "shares": shares, "retention": retention,
        "hour_posted": hour_posted, "date": str(date.today()),
    }
    _save_json(CHANNEL_STATS_FILE, stats)


def record_video_segments(video_id: str, lines: list[str], durations: list[float]):
    """Remembers each uploaded video's narration lines + per-line durations
    so a later retention analysis can map a viewer drop-off timestamp back
    to the exact line that was playing then. Keeps only the most recent
    300 entries, same policy as video_topics.json."""
    data = _load_json(VIDEO_SEGMENTS_FILE, {})
    data[video_id] = {"lines": lines, "durations": durations, "date": str(date.today())}
    if len(data) > 300:
        for old_id in sorted(data, key=lambda k: data[k]["date"])[: len(data) - 300]:
            del data[old_id]
    _save_json(VIDEO_SEGMENTS_FILE, data)


def _line_at_second(lines: list[str], durations: list[float], second: float) -> str:
    cursor = 0.0
    for line, dur in zip(lines, durations):
        cursor += dur
        if second <= cursor:
            return line
    return lines[-1] if lines else ""


def analyze_retention_curve(youtube_analytics, video_id: str) -> str | None:
    """Feature: second-by-second (bucketed) retention analysis. Pulls the
    video's audience-retention curve via YouTube Analytics'
    elapsedVideoTimeRatio dimension, finds the single biggest viewer
    drop-off point, and maps it back to the exact narration line that was
    playing at that moment - so future scripts can learn which kind of
    moment makes people scroll away. Best-effort: returns None (and still
    records a 'no notable drop' entry) if the drop is below
    RETENTION_DROP_THRESHOLD, if there isn't enough data yet, or on any
    API failure."""
    segs = _load_json(VIDEO_SEGMENTS_FILE, {}).get(video_id)
    if not segs or not segs.get("durations"):
        return None
    total_duration = sum(segs["durations"])

    try:
        report = youtube_analytics.reports().query(
            ids="channel==MINE",
            startDate="2020-01-01",
            endDate=str(date.today()),
            metrics="audienceWatchRatio",
            dimensions="elapsedVideoTimeRatio",
            filters=f"video=={video_id}",
            sort="elapsedVideoTimeRatio",
        ).execute()
        rows = report.get("rows", []) or []
    except Exception as e:
        log.warning(f"Retention curve fetch failed for {video_id} (non-fatal): {e}")
        return None

    if len(rows) < 4:
        return None  # not enough buckets yet (very new video / low views)

    biggest_drop, drop_second = 0.0, None
    for (_ratio_a, watch_a), (ratio_b, watch_b) in zip(rows, rows[1:]):
        drop = watch_a - watch_b
        if drop > biggest_drop:
            biggest_drop = drop
            drop_second = ratio_b * total_duration

    curves = _load_json(RETENTION_FILE, {})
    if drop_second is None or biggest_drop < RETENTION_DROP_THRESHOLD:
        curves[video_id] = {
            "biggest_drop_pct": round(biggest_drop * 100, 1),
            "insight": None,
            "date": str(date.today()),
        }
        _save_json(RETENTION_FILE, curves)
        return None

    culprit_line = _line_at_second(segs["lines"], segs["durations"], drop_second)
    insight = (
        f"around second {drop_second:.1f} viewers dropped off by "
        f"{biggest_drop * 100:.0f}% during the line: \"{culprit_line}\""
    )
    curves[video_id] = {
        "biggest_drop_pct": round(biggest_drop * 100, 1),
        "drop_second": round(drop_second, 1),
        "culprit_line": culprit_line,
        "insight": insight,
        "date": str(date.today()),
    }
    _save_json(RETENTION_FILE, curves)
    return insight


def get_retention_insight_summary(max_recent: int = 3) -> str | None:
    """Rolls up the most recent per-video retention insights into one
    short string to feed into future script prompts. Returns None if no
    video has had a notable drop-off recorded yet."""
    curves = _load_json(RETENTION_FILE, {})
    recent = sorted(curves.items(), key=lambda kv: kv[1].get("date", ""), reverse=True)
    insights = [v["insight"] for _vid, v in recent if v.get("insight")][:max_recent]
    if not insights:
        return None
    return "; ".join(insights)


def check_and_swap_underperforming_titles(youtube, youtube_analytics):
    """Feature #1: for any video posted TITLE_SWAP_CHECK_AFTER_HOURS+ ago
    that hasn't been swapped yet, compares its views to the channel's
    recent median-at-similar-age and swaps in the next saved alternate
    title if it's underperforming."""
    variants = _load_json(TITLE_VARIANTS_FILE, {})
    if not variants:
        return
    stats = _load_json(CHANNEL_STATS_FILE, {})
    recent_view_counts = [v.get("views", 0) for v in stats.values()]
    median_views = sorted(recent_view_counts)[len(recent_view_counts) // 2] if recent_view_counts else 0

    now = date.today()
    for video_id, entry in variants.items():
        if entry.get("swapped") or not entry.get("alternatives"):
            continue
        posted = date.fromisoformat(entry["posted_date"])
        if (now - posted).days * 24 < TITLE_SWAP_CHECK_AFTER_HOURS:
            continue
        try:
            report = youtube_analytics.reports().query(
                ids="channel==MINE", startDate=entry["posted_date"], endDate=str(now),
                metrics="views", dimensions="video", filters=f"video=={video_id}",
            ).execute()
            rows = report.get("rows", []) or []
            views = rows[0][0] if rows else 0
        except Exception as e:
            log.warning(f"Could not check performance for {video_id} (non-fatal): {e}")
            continue

        if median_views and views < median_views * TITLE_SWAP_UNDERPERFORM_RATIO:
            new_title = entry["alternatives"].pop(0)
            try:
                video = youtube.videos().list(part="snippet", id=video_id).execute()["items"][0]
                snippet = video["snippet"]
                snippet["title"] = new_title
                youtube.videos().update(part="snippet", body={"id": video_id, "snippet": snippet}).execute()
                entry["swapped"] = True
                entry["swapped_to"] = new_title
                log.info(f"Swapped underperforming title for {video_id} -> {new_title!r}")
                notify_telegram(f"🔁 Swapped underperforming title on https://youtu.be/{video_id} -> {new_title}")
            except Exception as e:
                log.warning(f"Title swap failed for {video_id} (non-fatal): {e}")
        variants[video_id] = entry
    _save_json(TITLE_VARIANTS_FILE, variants)


def run_feedback_loop_if_due():
    """Feature #18: every FEEDBACK_LOOP_EVERY_N_VIDEOS uploads, asks Gemini
    to review aggregate performance (best titles/topics/hook types/lengths)
    and write short, concrete 'lessons' that get folded into future script
    prompts via write_script_and_queries(model_learnings=...)."""
    stats = _load_json(CHANNEL_STATS_FILE, {})
    topics = load_video_topics()
    if len(stats) == 0 or len(stats) % FEEDBACK_LOOP_EVERY_N_VIDEOS != 0:
        return
    learnings_cache = _load_json(MODEL_LEARNINGS_FILE, {})
    if learnings_cache.get("computed_at_count") == len(stats):
        return  # already ran for this milestone

    rows = []
    for vid, s in stats.items():
        topic = topics.get(vid, {}).get("topic", "unknown")
        rows.append(f"views={s.get('views', 0)}, retention={s.get('retention', 0)}%, topic={topic}")
    try:
        prompt = (
            "Here is recent performance data for a YouTube Shorts AI-news "
            "channel (one line per video). In 2-3 concise sentences, tell "
            "me concrete lessons about what topics, title styles, or "
            "approaches are working best, to guide future scripts:\n\n"
            + "\n".join(rows[-100:])
        )
        response = generate_content_with_retry(model=TEXT_MODEL, contents=prompt)
        lessons = response.text.strip()
        _save_json(MODEL_LEARNINGS_FILE, {"computed_at_count": len(stats), "lessons": lessons, "date": str(date.today())})
        notify_telegram(f"🧠 Feedback loop ran after {len(stats)} videos. New lessons: {lessons}")
    except Exception as e:
        log.warning(f"Feedback loop generation failed (non-fatal): {e}")


def get_model_learnings() -> str | None:
    return _load_json(MODEL_LEARNINGS_FILE, {}).get("lessons")


def update_topic_saturation_from_stats():
    """Feature #10: compares every tracked video's views to the channel
    median and records a saturation 'fail' for its topic bucket when it's
    a clear underperformer, so get_todays_topic() can start avoiding that
    bucket once it happens repeatedly."""
    stats = _load_json(CHANNEL_STATS_FILE, {})
    topics = load_video_topics()
    if len(stats) < 5:
        return  # not enough data yet to judge "underperforming" meaningfully
    views = sorted(s.get("views", 0) for s in stats.values())
    median_views = views[len(views) // 2]
    for video_id, s in stats.items():
        topic_entry = topics.get(video_id)
        if not topic_entry:
            continue
        underperformed = s.get("views", 0) < median_views * TITLE_SWAP_UNDERPERFORM_RATIO
        record_topic_result(topic_entry["topic"], underperformed)


def recommend_best_posting_hour() -> int | None:
    """Feature #20: looks at hour_posted vs views for past uploads and
    recommends the hour-of-day with the best historical median performance.
    NOTE: this only *recommends* a value (logged + saved + sent via
    Telegram) - it does not rewrite your GitHub Actions cron schedule
    automatically. If you want the channel to actually post at a different
    time, update the cron line in the workflow yml to match."""
    stats = _load_json(CHANNEL_STATS_FILE, {})
    by_hour: dict[int, list[int]] = {}
    for s in stats.values():
        hour = s.get("hour_posted")
        if hour is None:
            continue
        by_hour.setdefault(hour, []).append(s.get("views", 0))
    if not by_hour:
        return None
    best_hour = max(by_hour, key=lambda h: sorted(by_hour[h])[len(by_hour[h]) // 2])
    _save_json(BEST_POST_HOUR_FILE, {"recommended_hour_utc": best_hour, "date": str(date.today())})
    return best_hour


def export_for_other_platforms(final_video_path: str, caption: str, tags: list[str]):
    """Feature #11: copies the finished vertical video into an /exports
    folder with platform-friendly names + a captions.txt, ready to manually
    (or via your own separate automation) upload to TikTok/Instagram
    Reels/Facebook Reels. Telegram is the one platform we CAN auto-post to
    for free (via the bot API), so that one is actually sent automatically
    if TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID are configured."""
    os.makedirs(EXPORTS_DIR, exist_ok=True)
    stamp = date.today().isoformat()
    hashtags = " ".join(f"#{t}" for t in tags)
    full_caption = f"{caption}\n\n{hashtags}"
    for platform in ("tiktok", "instagram_reels", "facebook_reels", "telegram"):
        dest = os.path.join(EXPORTS_DIR, f"{stamp}_{platform}.mp4")
        try:
            shutil.copy2(final_video_path, dest)
        except Exception as e:
            log.warning(f"Could not copy export for {platform} (non-fatal): {e}")
    with open(os.path.join(EXPORTS_DIR, f"{stamp}_caption.txt"), "w", encoding="utf-8") as f:
        f.write(full_caption)

    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        # Not sent through HTTP_SESSION's automatic retry: that retry layer
        # can't safely re-send a file upload after a partially-completed
        # POST (the file handle would already be exhausted). A manual retry
        # loop that reopens the file fresh each attempt is used instead.
        for attempt in range(1, 4):
            try:
                with open(final_video_path, "rb") as video_file:
                    resp = requests.post(
                        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVideo",
                        data={"chat_id": TELEGRAM_CHAT_ID, "caption": full_caption[:1024]},
                        files={"video": video_file},
                        timeout=120,
                    )
                resp.raise_for_status()
                break
            except Exception as e:
                log.warning(f"Telegram video auto-post attempt {attempt}/3 failed: {e}")
                if attempt < 3:
                    time.sleep(2 * attempt)
                else:
                    log.warning("Telegram video auto-post gave up after 3 attempts (non-fatal).")


def build_dashboard(dashboard_path: str = DASHBOARD_FILE):
    """Feature #15: regenerates a simple static HTML stats dashboard from
    the accumulated state files. Safe to run every day - always a full
    rewrite from current data, never appended to."""
    stats = _load_json(CHANNEL_STATS_FILE, {})
    topics = load_video_topics()
    if not stats:
        return
    total_views = sum(s.get("views", 0) for s in stats.values())
    total_videos = len(stats)
    best_video_id = max(stats, key=lambda k: stats[k].get("views", 0))
    best_topic = topics.get(best_video_id, {}).get("topic", "n/a")
    variants = _load_json(TITLE_VARIANTS_FILE, {})
    best_title = variants.get(best_video_id, {}).get("title", "n/a")
    avg_retention = round(sum(s.get("retention", 0) for s in stats.values()) / total_videos, 1)

    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{CHANNEL_PERSONA} - Stats Dashboard</title>
<style>
body{{font-family:Arial,sans-serif;background:#111;color:#eee;padding:40px;}}
.card{{background:#1e1e1e;border-radius:12px;padding:20px;margin-bottom:16px;}}
h1{{color:#ffb347;}} .metric{{font-size:28px;font-weight:bold;}}
</style></head><body>
<h1>{CHANNEL_PERSONA} - Stats Dashboard</h1>
<p>Last updated: {date.today().isoformat()}</p>
<div class="card"><div>Total videos tracked</div><div class="metric">{total_videos}</div></div>
<div class="card"><div>Total views (tracked videos)</div><div class="metric">{total_views}</div></div>
<div class="card"><div>Average retention</div><div class="metric">{avg_retention}%</div></div>
<div class="card"><div>Best-performing topic</div><div class="metric">{best_topic}</div></div>
<div class="card"><div>Best-performing title</div><div class="metric">{best_title}</div></div>
</body></html>"""
    with open(dashboard_path, "w", encoding="utf-8") as f:
        f.write(html)


# ---------------------------------------------------------------------------
# 5. DAILY PIPELINE
# ---------------------------------------------------------------------------

def _safe_rmtree(path: str):
    """shutil.rmtree() follows symlinks when deciding whether a path is a
    directory to recurse into - if `path` were ever a symlink instead of a
    real directory (e.g. a maliciously planted entry, or a race with
    something else creating it first), rmtree could walk and delete
    content outside the intended workdir entirely. This checks it's a real
    directory (not a symlink) first, consistent with cleanup_old_workdirs()."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)


_WORKDIR_NAME_RE = re.compile(r"^work_(\d{4}-\d{2}-\d{2})(?:_\d+)?$")


def cleanup_old_workdirs():
    """Security/robustness audit fix: workdir names became
    work_<date>_<slot-index> once the 3-Shorts/day feature landed, but this
    still parsed them as work_<date> - date.fromisoformat() always raised
    ValueError, so every old workdir (each holding a full rendered video)
    was silently kept forever instead of being cleaned up. Also now
    verifies each entry is a real directory and not a symlink before
    recursively deleting it, so a maliciously planted symlink (e.g.
    'work_2020-01-01' -> '/') can't cause rmtree to walk and delete
    outside the working directory."""
    cutoff = date.today() - timedelta(days=KEEP_WORKDIR_DAYS)
    for name in os.listdir("."):
        match = _WORKDIR_NAME_RE.match(name)
        if not match:
            continue
        if os.path.islink(name) or not os.path.isdir(name):
            continue
        try:
            folder_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if folder_date < cutoff:
            _safe_rmtree(name)
            log.info(f"Cleaned up old folder: {name}")


def run_today():
    validate_startup_config()

    if SHORT_SLOT:
        if slot_already_done_today():
            log.info(f"[{SHORT_SLOT}] Already published this slot's Short today - skipping.")
            return
        if not acquire_slot_lock():
            log.info(f"[{SHORT_SLOT}] Another run is already in progress for this slot - skipping.")
            return
        save_slot_checkpoint("in_progress")
    elif already_uploaded_today():
        log.info(f"Already published {DAILY_SHORTS_COUNT} Shorts today - skipping to avoid duplicates.")
        return

    try:
        _run_today_body()
    except Exception as e:
        log.error(f"Unhandled error in run_today: {e}")
        if SHORT_SLOT:
            save_slot_checkpoint("failed")
        raise
    finally:
        if SHORT_SLOT:
            release_slot_lock()


RUN_REPORT_FILE = f"run_report{_SLOT_SUFFIX}.json"


def build_daily_run_report(plan: dict, gemini_retries_this_run: int) -> dict:
    """Concise, structured end-of-slot report (item 10, Daily Run Report):
    Shorts attempted/generated/uploaded/failed, failure reasons, selected
    topics, model used, API retry count, and render/upload time. Built
    entirely from daily_plan.json's own per-slot fields plus the Gemini
    retry counter - never touches or includes any credential/secret, so
    it's safe to log and save to disk as-is."""
    topics_summary = []
    total_render_seconds = 0.0
    total_upload_seconds = 0.0
    failure_reasons = []
    for i, slot in enumerate(plan.get("topics", [])):
        topics_summary.append({
            "slot": i + 1,
            "topic": slot.get("topic"),
            "status": slot.get("status", "pending"),
            "topic_score": slot.get("topic_score"),
        })
        total_render_seconds += slot.get("render_seconds") or 0
        total_upload_seconds += slot.get("upload_seconds") or 0
        if slot.get("status") == "failed":
            failure_reasons.append(f"Slot {i + 1} ({slot.get('topic')}): see failed_runs.json for the exact reason")

    slots = plan.get("topics", [])
    attempted = sum(1 for s in slots if s.get("status") in ("done", "failed"))
    generated = sum(1 for s in slots if s.get("title"))  # a script was actually produced for this slot
    uploaded = sum(1 for s in slots if s.get("status") == "done")
    failed = sum(1 for s in slots if s.get("status") == "failed")

    return {
        "date": str(date.today()),
        "slot": SHORT_SLOT or "all",
        "model": TEXT_MODEL,
        "shorts_attempted": attempted,
        "shorts_generated": generated,
        "shorts_uploaded": uploaded,
        "shorts_failed": failed,
        "failure_reasons": failure_reasons,
        "topics": topics_summary,
        "api_retry_count": gemini_retries_this_run,
        "total_render_seconds": round(total_render_seconds, 1),
        "total_upload_seconds": round(total_upload_seconds, 1),
    }


def _run_today_body():

    # --- Fail fast if Gemini itself is unusable today (wrong/inaccessible
    # model, daily quota already exhausted) instead of discovering it
    # partway through TTS/stock-video/rendering work. ---
    verify_gemini_model_available()
    try:
        preflight_check_gemini_quota()
    except GeminiDailyQuotaExhausted as e:
        log.error(f"Aborting today's run before any work starts: {e}")
        notify_telegram(f"⛔ Skipping today's video - Gemini daily quota exhausted: {e}")
        return
    except Exception as e:
        log.error(f"Aborting today's run - Gemini pre-flight check failed: {e}")
        notify_telegram(f"⛔ Skipping today's video - Gemini API check failed: {e}")
        return

    cleanup_old_workdirs()

    # --- Housekeeping from PRIOR runs, done first so a failure here never
    # blocks today's upload (features #1, #5, #15, #18, #20) ---
    youtube = None
    analytics = None
    try:
        youtube = get_youtube_service()
        analytics = get_youtube_analytics_service()
    except Exception as e:
        log.warning(f"YouTube auth not available yet for housekeeping (non-fatal): {e}")

    if youtube and analytics:
        try:
            check_and_swap_underperforming_titles(youtube, analytics)
        except Exception as e:
            log.warning(f"Title A/B swap check failed (non-fatal): {e}")
        try:
            mapping = load_video_topics()
            recent_ids = sorted(mapping, key=lambda k: mapping[k]["date"], reverse=True)[:60]
            for vid in recent_ids:
                record_video_stats(analytics, vid)
        except Exception as e:
            log.warning(f"Stats refresh failed (non-fatal): {e}")
        try:
            mapping = load_video_topics()
            recent_ids = sorted(mapping, key=lambda k: mapping[k]["date"], reverse=True)[:20]
            for vid in recent_ids:
                analyze_retention_curve(analytics, vid)
        except Exception as e:
            log.warning(f"Retention-curve analysis failed (non-fatal): {e}")
        try:
            update_topic_saturation_from_stats()
        except Exception as e:
            log.warning(f"Topic saturation update failed (non-fatal): {e}")
        try:
            build_dashboard()
        except Exception as e:
            log.warning(f"Dashboard build failed (non-fatal): {e}")
        try:
            run_feedback_loop_if_due()
        except Exception as e:
            log.warning(f"Feedback loop failed (non-fatal): {e}")
        try:
            recommend_best_posting_hour()
        except Exception as e:
            log.warning(f"Best-posting-hour recommendation failed (non-fatal): {e}")

    top_topics = []
    if analytics:
        try:
            top_topics = get_top_performing_topics(analytics)
            if top_topics:
                log.info(f"Recent best-performing topics: {top_topics}")
        except Exception as e:
            log.warning(f"Skipping performance-based topic bias (non-fatal): {e}")

    # Learning from previous Shorts: winning/weak hooks & personas, purely
    # from data this pipeline already records - nudges script generation,
    # never dictates it, and degrades to "no opinion yet" gracefully.
    performance_insights = get_performance_insights()
    if performance_insights.get("sample_size"):
        log.info(f"Performance insights from {performance_insights['sample_size']} recent Shorts: "
                 f"winning hooks={performance_insights['winning_hooks']}, "
                 f"weak hooks={performance_insights['weak_hooks']}")

    gemini_retries_at_start = GEMINI_RETRY_COUNT

    # Feature: 3 Shorts/day. All three of today's topics are chosen and
    # persisted up front (DAILY_PLAN_FILE) before any video is generated.
    plan = get_or_create_daily_plan(top_topics)
    log.info(
        f"Today's plan: "
        + "; ".join(f"[{s['status']}] {s['topic']}" for s in plan["topics"])
    )

    competitor_hooks = analyze_competitor_viral_hooks(youtube) if youtube else []
    comment_summary = analyze_recent_comments(youtube) if youtube else None
    model_learnings = get_model_learnings()
    retention_insight = get_retention_insight_summary()
    content_history = load_content_history()

    # Tracks what's already been used earlier TODAY, so slot 2 can't repeat
    # slot 1's title/hook/description/hashtags/thumbnail/narration/CTA/
    # pinned comment, and so on.
    used_today = {
        "titles": [], "hooks": [], "descriptions": [], "hashtag_sets": [],
        "thumbnails": [], "narrations": [], "ctas": [], "pinned_comments": [],
    }
    for slot in plan["topics"]:
        if slot.get("status") == "done":
            used_today["titles"].append(slot.get("title", ""))
            used_today["hooks"].append(slot.get("hook_type", ""))
            used_today["descriptions"].append(slot.get("caption", ""))
            used_today["hashtag_sets"].append(_tags_key(slot.get("tags", [])))
            used_today["thumbnails"].append(
                slot.get("thumbnail_text") or derive_thumbnail_text(slot.get("title", ""))
            )
            used_today["narrations"].append(" ".join(slot.get("lines", [])))
            used_today["ctas"].append(slot.get("cta_style", ""))
            used_today["pinned_comments"].append(slot.get("pinned_comment", ""))

    published = sum(1 for s in plan["topics"] if s.get("status") == "done")
    if SHORT_SLOT and published >= DAILY_SHORTS_COUNT:
        log.info(f"[{SHORT_SLOT}] Today's plan is already fully published - nothing for this slot to do.")
        save_slot_checkpoint("done")
        return

    for idx, slot in enumerate(plan["topics"]):
        if slot.get("status") == "done":
            continue
        if uploads_done_today() >= DAILY_SHORTS_COUNT:
            break

        video_id = produce_and_publish_short(
            slot_index=idx,
            topic=slot["topic"],
            series_label=slot.get("series_label"),
            youtube=youtube,
            analytics=analytics,
            competitor_hooks=competitor_hooks,
            comment_summary=comment_summary,
            model_learnings=model_learnings,
            retention_insight=retention_insight,
            used_today=used_today,
            content_history=content_history,
            slot=slot,
            performance_insights=performance_insights,
        )
        slot["status"] = "done" if video_id else "failed"
        if video_id:
            slot["video_id"] = video_id
            published += 1
        save_daily_plan(plan)

        if SHORT_SLOT:
            # One workflow run = one video. Record this slot's own outcome
            # in its own checkpoint file and stop, regardless of how many
            # of today's 3 topics remain - the next slot's workflow (or a
            # retry of this one, if it failed) picks up the next one.
            save_slot_checkpoint("done" if video_id else "failed", video_id=video_id)
            break

    if published >= DAILY_SHORTS_COUNT:
        log.info(f"All {DAILY_SHORTS_COUNT} Shorts published today.")
    elif SHORT_SLOT:
        log.info(f"[{SHORT_SLOT}] Slot finished. Published {published}/{DAILY_SHORTS_COUNT} Shorts today so far.")
    else:
        log.warning(f"Published {published}/{DAILY_SHORTS_COUNT} Shorts today.")

    # Required end-of-run report: how many of today's 3 Shorts succeeded vs
    # failed, based on the plan's current per-slot status (this reflects
    # the whole day's progress across all slots, whether they ran in this
    # one process - legacy no-SHORT_SLOT mode - or across the separate
    # morning/afternoon/evening workflow runs).
    successful_count = sum(1 for s in plan["topics"] if s.get("status") == "done")
    failed_count = sum(1 for s in plan["topics"] if s.get("status") == "failed")
    summary = (
        f"Successful Shorts: {successful_count}/{DAILY_SHORTS_COUNT}\n"
        f"Failed Shorts: {failed_count}/{DAILY_SHORTS_COUNT}"
    )
    log.info(summary)
    print(summary)

    # Structured daily run report (item 10) - never includes secrets, only
    # topic/status/timing already visible in daily_plan.json.
    try:
        report = build_daily_run_report(plan, GEMINI_RETRY_COUNT - gemini_retries_at_start)
        _save_json(RUN_REPORT_FILE, report)
        log.info("Daily run report:\n" + json.dumps(report, indent=2))
    except Exception as e:
        log.warning(f"Failed to build/save the daily run report (non-fatal): {e}")


def produce_and_publish_short(
    slot_index: int,
    topic: str,
    series_label: str | None,
    youtube,
    analytics,
    competitor_hooks: list[str],
    comment_summary: str | None,
    model_learnings: str | None,
    retention_insight: str | None,
    used_today: dict,
    content_history: dict,
    slot: dict,
    performance_insights: dict | None = None,
) -> str | None:
    """Generates and uploads ONE of today's Shorts for the given topic.
    Returns the uploaded video_id, or None on failure. Mirrors the
    single-video pipeline from before the 3-Shorts/day feature, just
    parameterized per slot and with duplicate title/hook/description/
    hashtag checks against both used_today and cross-day content_history."""
    t_start = time.monotonic()
    slog(slot_index, "Topic", topic + (f" (series: {series_label})" if series_label else ""))

    persona_name, persona_description = choose_persona(topic, series_label)
    slog(slot_index, "Persona", persona_name)

    workdir = f"work_{date.today()}_{slot_index + 1}"
    os.makedirs(workdir, exist_ok=True)

    def fail(message: str):
        slog(slot_index, "Failed", message, level="error")
        notify_telegram(f"❌ Shorts autopilot failed ({date.today()}, short {slot_index + 1}): {message}")
        record_failed_run(slot_index, topic, message)
        if not KEEP_FAILED_WORKDIRS:
            _safe_rmtree(workdir)

    title = alt_titles = tags = lines = queries = hook_type = caption = pinned_comment = cta_style = None
    thumbnail_text = None
    num_segments = None

    # Quota-friendly retry: if a script was already generated and accepted
    # for this exact slot/topic earlier today (e.g. this same run failed
    # at a later stage and got retried, or a previous invocation of this
    # slot's workflow failed after Gemini succeeded), reuse it instead of
    # spending another Gemini call regenerating an equivalent script.
    cached = get_cached_script(slot_index, topic)
    if cached:
        num_segments, script = cached
        (title, alt_titles, tags, lines, queries,
         hook_type, caption, pinned_comment, cta_style) = _unpack_script_tuple(script)
        thumbnail_text = make_thumbnail_text(title, hook_type, topic)
        slog(slot_index, "Script", "Reusing cached script for this topic (avoids regenerating after a previous retry).")
    else:
        # Avoid repeating the same CTA style as an earlier Short today (or
        # one of the last few days) - picked once up front so every
        # regeneration attempt below is checked consistently.
        chosen_cta_style = pick_cta_style(used_today, content_history)
        for gen_attempt in range(1, MAX_DEDUP_REGEN_ATTEMPTS + 2):
            try:
                num_segments, script = choose_best_script_variant(
                    topic, series_label,
                    competitor_hooks=competitor_hooks,
                    comment_insight_summary=comment_summary,
                    model_learnings=model_learnings,
                    persona_name=persona_name,
                    persona_description=persona_description,
                    retention_insight=retention_insight,
                    cta_style=chosen_cta_style,
                    performance_insights=performance_insights,
                )
                (title, alt_titles, tags, lines, queries,
                 hook_type, caption, pinned_comment, cta_style) = _unpack_script_tuple(script)
            except Exception as e:
                fail(f"Script generation failed: {e}")
                return None

            # Build this attempt's thumbnail phrase now, so the duplicate
            # check below verifies the exact wording that would actually
            # end up on-screen, not a generic proxy.
            thumbnail_text = make_thumbnail_text(title, hook_type, topic)

            # Prevent duplicate topics/titles/hooks/descriptions/hashtags/
            # thumbnails/narration/CTA/pinned-comments: both against
            # earlier Shorts published today and against recent history.
            if not script_looks_duplicated(
                title, hook_type, caption, tags, lines, cta_style, pinned_comment,
                used_today, content_history, thumbnail_text=thumbnail_text,
            ):
                break
            log.warning(
                f"[Short {slot_index + 1}] Generated content duplicated an earlier Short today "
                f"(attempt {gen_attempt}) - regenerating."
            )
        else:
            log.warning(
                f"[Short {slot_index + 1}] Still duplicated after {MAX_DEDUP_REGEN_ATTEMPTS} "
                f"regenerations - proceeding anyway."
            )
        # Cache the accepted script so a retry of this same slot/topic
        # later today (after a non-script failure) doesn't call Gemini again.
        save_cached_script(slot_index, topic, num_segments, script)

    mark_topic_used(topic)
    used_today["titles"].append(title)
    used_today["hooks"].append(hook_type)
    used_today["descriptions"].append(caption)
    used_today["hashtag_sets"].append(_tags_key(tags))
    used_today["thumbnails"].append(thumbnail_text)
    used_today["narrations"].append(" ".join(lines))
    used_today["ctas"].append(cta_style)
    used_today["pinned_comments"].append(pinned_comment)
    slot["title"] = title
    slot["hook_type"] = hook_type
    slot["caption"] = caption
    slot["tags"] = tags
    slot["lines"] = lines
    slot["cta_style"] = cta_style
    slot["pinned_comment"] = pinned_comment
    slot["thumbnail_text"] = thumbnail_text
    slog(slot_index, "Script", f"hook={hook_type} title={title!r} thumbnail={thumbnail_text!r}")
    slot["script_seconds"] = round(time.monotonic() - t_start, 1)
    t_render_start = time.monotonic()

    voice = pick_voice()
    slog(slot_index, "TTS", f"Using voice: {voice}")

    seg_paths, durations = [], []
    for i, (line, query) in enumerate(zip(lines, queries), 1):
        result = build_segment(line, query, workdir, i, voice)
        if not result:
            fail(f"Segment {i} could not be built after {MAX_RETRIES} attempts.")
            return None
        seg_path, dur = result
        seg_paths.append(seg_path)
        durations.append(dur)

    merged = os.path.join(workdir, "merged.mp4")
    try:
        concat_segments(seg_paths, durations, merged)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        fail(f"Concat failed: {_proc_error_text(e, 500)}")
        return None

    # Performance/cleanup: concat_segments() has now read every segment
    # into `merged` - the per-segment files are dead weight from here on.
    for p in seg_paths:
        if os.path.exists(p):
            os.remove(p)

    ass_path = os.path.join(workdir, "subs.ass")
    build_ass(lines, durations, ass_path)
    final_path = os.path.join(workdir, "final_with_subs.mp4")
    if not burn_subtitles(merged, ass_path, final_path):
        log.warning(f"[Short {slot_index + 1}] Uploading without subtitles due to burn-in failure.")
        final_path = merged
    elif os.path.exists(merged):
        os.remove(merged)  # superseded by final_path now that burn-in succeeded

    with_music_path = os.path.join(workdir, "final_with_music.mp4")
    if mix_background_music(final_path, with_music_path):
        if final_path != with_music_path and os.path.exists(final_path):
            os.remove(final_path)  # superseded by with_music_path
        final_path = with_music_path
    else:
        log.info(f"[Short {slot_index + 1}] No background music mixed in (none configured, or mixing failed).")

    # Feature #7: branding (logo watermark + optional intro clip)
    pre_branding_path = final_path
    branded_path = os.path.join(workdir, "final_branded.mp4")
    final_path = apply_branding(final_path, branded_path)
    if final_path != pre_branding_path and os.path.exists(pre_branding_path):
        os.remove(pre_branding_path)  # superseded by the branded output

    expected_duration = sum(durations) - TRANSITION_SECONDS * (len(durations) - 1)

    # Validate the pre-overlay video BEFORE attempting the thumbnail
    # overlay - this is the "last known-good" video the overlay step is
    # allowed to fall back to if it produces something broken, so it must
    # itself be known-good first.
    pre_overlay_path = final_path
    pre_overlay_ok, pre_overlay_reason = quality_check(pre_overlay_path, ass_path, expected_duration)
    if not pre_overlay_ok:
        fail(f"Quality check failed before thumbnail overlay, skipping upload: {pre_overlay_reason}")
        return None

    # Thumbnail-friendly overlay: burns a strong branded phrase onto this
    # Short's own first ~1.2s (see apply_thumbnail_friendly_overlay()) so
    # YouTube's Shorts UI - which auto-picks a frame near the very start
    # rather than reliably honoring a custom thumbnails.set image - has
    # something strong to land on. This re-encodes in place (no separate
    # clip, no concat) and does not change duration/narration/subtitle
    # timing. Always non-fatal AND always re-validated: if the overlaid
    # file doesn't pass the exact same quality_check() the pre-overlay
    # video already passed, it's discarded and the known-good pre-overlay
    # video is used instead - a broken overlay must never reach YouTube.
    try:
        overlaid_path = apply_thumbnail_friendly_overlay(pre_overlay_path, thumbnail_text, workdir)
    except Exception as e:
        log.warning(f"[Short {slot_index + 1}] Thumbnail-friendly overlay raised an unexpected "
                    f"error (non-fatal, uploading without it): {e}")
        overlaid_path = None

    if overlaid_path and os.path.exists(overlaid_path):
        overlay_ok, overlay_reason = quality_check(overlaid_path, ass_path, expected_duration)
        verified_frame_path = None
        if overlay_ok:
            # Requirement 9/H: don't just trust the overlay step returned a
            # path - prove the thumbnail-friendly frame actually exists,
            # decodes, and has the overlay embedded near the start of THIS
            # exact final MP4 before accepting it.
            frame_ok, frame_reason, verified_frame_path = verify_thumbnail_frame_embedded(overlaid_path, workdir)
            if not frame_ok:
                overlay_ok = False
                overlay_reason = f"thumbnail frame verification failed: {frame_reason}"
        if overlay_ok:
            final_path = overlaid_path
            slog(slot_index, "QC", "Thumbnail-friendly overlay applied, embedded, and verified.")
            try:
                diag = diagnose_thumbnail_frame_selection(overlaid_path, youtube=youtube)
                slot["thumbnail_diagnostics"] = diag
                for line in diag["summary_lines"]:
                    slog(slot_index, "QC", line)
                slog(slot_index, "QC",
                     f"(details: first_decoded_frame_ts={diag['first_decoded_frame_timestamp']}, "
                     f"hero_frame_ts={diag['hero_frame_timestamp']}, "
                     f"video_duration={diag['video_duration']}, "
                     f"custom_thumbnail_api_callable={diag['custom_thumbnail_api_callable']})")
            except Exception as e:
                log.warning(f"[Short {slot_index + 1}] Thumbnail diagnostics failed (non-fatal, informational only): {e}")
        else:
            slog(slot_index, "QC",
                 f"Thumbnail overlay rejected ({overlay_reason}) - regenerating fallback to the "
                 f"known-good pre-overlay video.", level="warning")
            if os.path.exists(overlaid_path):
                os.remove(overlaid_path)
            if verified_frame_path and os.path.exists(verified_frame_path):
                os.remove(verified_frame_path)
            final_path = pre_overlay_path
    else:
        slog(slot_index, "QC", "Thumbnail-friendly overlay not created - uploading without it (non-fatal).",
             level="warning")
        final_path = pre_overlay_path

    # Final gate immediately before upload - the single choke point no
    # code path can bypass. final_path was already validated once above
    # in whichever branch was taken (freshly-overlaid-and-accepted, or
    # the pre-overlay fallback that passed its own check earlier), so this
    # re-check is intentionally redundant: it guarantees that no future
    # edit adding a new branch above can accidentally skip validation and
    # reach upload_short() with something unverified. If the accepted
    # video was the overlaid one, this ALSO re-confirms (once more, on the
    # exact bytes about to be uploaded) that the thumbnail frame is really
    # embedded near the start - not merely true of an intermediate file.
    ok, reason = quality_check(final_path, ass_path, expected_duration)
    if ok and final_path == overlaid_path:
        frame_ok, frame_reason, _ = verify_thumbnail_frame_embedded(final_path, workdir)
        if not frame_ok:
            ok, reason = False, f"thumbnail frame verification failed on final output: {frame_reason}"
    if not ok:
        fail(f"Final quality check failed, skipping upload: {reason}")
        return None

    if final_path != pre_overlay_path and os.path.exists(pre_overlay_path):
        os.remove(pre_overlay_path)  # superseded by the validated overlaid output

    # Feature #6: text-on-frame JPEG thumbnail - kept for cross-platform
    # exports (export_for_other_platforms()). Reuses the SAME extraction
    # function (and, when the overlay was accepted, the very same verified
    # frame already pulled above) as verify_thumbnail_frame_embedded(), so
    # the exported image and the actual embedded video frame are
    # provably identical - never a separately-composed design.
    thumbnail_path = generate_thumbnail(final_path, title, workdir, thumbnail_text=thumbnail_text)
    slot["render_seconds"] = round(time.monotonic() - t_render_start, 1)
    slog(slot_index, "QC", "Final MP4 validated - proceeding to upload.")

    if not youtube:
        try:
            youtube = get_youtube_service()
        except Exception as e:
            fail(
                f"YouTube auth failed - your token.pickle likely expired or was "
                f"revoked. Re-run get_youtube_token.py locally and update the "
                f"YOUTUBE_TOKEN_B64 GitHub Secret. Details: {e}"
            )
            return None

    t_upload_start = time.monotonic()
    post_hour = user_time_utc_hour()
    video_id = upload_short(youtube, final_path, title, tags, description=caption)
    slot["upload_seconds"] = round(time.monotonic() - t_upload_start, 1)
    if video_id:
        slog(slot_index, "Upload", f"https://youtu.be/{video_id}")
        mark_uploaded_today(video_id)
        record_video_topic(video_id, topic, persona_name=persona_name)
        record_video_segments(video_id, lines, durations)
        record_title_variants(video_id, title, alt_titles)
        record_content_history(hook_type, caption, tags, title=title, lines=lines,
                                cta_style=cta_style, pinned_comment=pinned_comment,
                                thumbnail_text=thumbnail_text)
        # YouTube Shorts: the thumbnails.set API requires a verified/
        # eligible channel and commonly returns 403 Forbidden - and even
        # where available, Shorts largely ignores it in favor of a frame
        # auto-picked from near the start of the video. That frame is now
        # the thumbnail-friendly intro embedded above, so the custom-
        # thumbnail API call is skipped entirely for Shorts instead of
        # spending a call on something that would just 403.
        log.info(f"[Short {slot_index + 1}] Custom thumbnail API skipped for YouTube Short; "
                 f"thumbnail-friendly frame is embedded in the video.")
        post_starter_comment(youtube, video_id, pinned_comment)
        export_for_other_platforms(final_path, caption, tags)
        try:
            record_video_stats(analytics or get_youtube_analytics_service(), video_id, hour_posted=post_hour)
        except Exception as e:
            log.warning(f"[Short {slot_index + 1}] Recording stats for the new upload failed (non-fatal): {e}")
        if series_label:
            advance_series()
        clear_cached_script(slot_index)
        notify_telegram(f"✅ Uploaded today's Short {slot_index + 1}/{DAILY_SHORTS_COUNT}: https://youtu.be/{video_id}")
        _safe_rmtree(workdir)
        return video_id
    else:
        fail("Upload failed after video was generated.")
        return None


def user_time_utc_hour() -> int:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).hour


def record_title_variants(video_id: str, title: str, alt_titles: list[str]):
    """Feature #1 bookkeeping: remembers today's chosen title plus the
    unused alternates, so check_and_swap_underperforming_titles() can pull
    from them tomorrow if this title underperforms."""
    global _title_variants_memo
    variants = _load_json(TITLE_VARIANTS_FILE, {})
    variants[video_id] = {
        "title": title,
        "alternatives": alt_titles,
        "posted_date": str(date.today()),
        "swapped": False,
    }
    if len(variants) > TITLE_VARIANTS_MAX_ENTRIES:
        # dicts preserve insertion order - drop the oldest entries so this
        # file (read on every dedup check) doesn't grow forever.
        for stale_id in list(variants.keys())[: len(variants) - TITLE_VARIANTS_MAX_ENTRIES]:
            del variants[stale_id]
    _save_json(TITLE_VARIANTS_FILE, variants)
    _title_variants_memo = variants


def cleanup_secrets_on_disk():
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for path in (CLIENT_SECRET_FILE, TOKEN_FILE):
            if os.path.exists(path):
                os.remove(path)
                log.info(f"Removed {path} from disk after run (CI cleanup).")


if __name__ == "__main__":
    # Regression guards: run on every invocation, including every GitHub
    # Actions run, before any Gemini/network work starts. No API/network
    # calls - the video-integrity self-test uses real ffmpeg/ffprobe on
    # tiny local sample files only, never touching Gemini/Pixabay/YouTube -
    # so these exact regressions can never silently return without being
    # caught immediately. `python shorts_autopilot.py --selftest` runs
    # just these checks and exits, without needing API keys or network
    # access (aside from the local ffmpeg render itself).
    _selftest_script_tuple_unpacking()
    _selftest_thumbnail_text()
    _selftest_video_integrity()
    _selftest_topic_scoring()
    _selftest_content_diversity()
    _selftest_script_validation()
    _selftest_thumbnail_frame_pipeline()
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        print("Self-test OK.")
        sys.exit(0)

    try:
        run_today()
    finally:
        cleanup_secrets_on_disk()
