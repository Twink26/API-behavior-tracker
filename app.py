"""
API Behavior Tracker - Main Application
Monitors and logs all API requests, stores them in PostgreSQL,
and provides analytics endpoints.
"""

import os
import time
import logging
import atexit
import hashlib
import hmac
import math
import queue
import secrets
import signal
import threading
from datetime import datetime, timezone, timedelta
from functools import wraps
from flask import Flask, request, jsonify, render_template, send_from_directory
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, desc, case
import boto3
from botocore.exceptions import ClientError

# Initialize Flask app
app = Flask(__name__)
CORS(app)

# Do not write these to the request log (edit this list as needed).
# '/api/analytics' also skips everything under /api/analytics/.
SKIP_LOG_PATHS = [
    '/',
    '/health',
    '/dashboard',
    '/api/analytics',
    '/api/ingest',
    '/api/projects',
]

# Files browsers and crawlers request on their own. Logging them would add a 404
# "error" to the tracker's stats for every page view.
BROWSER_NOISE_PATHS = ('/favicon.ico', '/robots.txt', '/sitemap.xml')
BROWSER_NOISE_PREFIXES = ('/apple-touch-icon', '/.well-known/')

# Ingestion limits / admin auth
INGEST_MAX_EVENTS = int(os.getenv('INGEST_MAX_EVENTS', '500'))
INGEST_MAX_FUTURE_SECONDS = 300
ADMIN_TOKEN = os.getenv('ADMIN_TOKEN', '')

# Async log queue (request never waits on the DB)
LOG_QUEUE_MAX = int(os.getenv('LOG_QUEUE_MAX', '10000'))
LOG_BATCH_SIZE = int(os.getenv('LOG_BATCH_SIZE', '100'))
LOG_FLUSH_SECONDS = float(os.getenv('LOG_FLUSH_SECONDS', '2'))
# A batch whose insert fails is retried on later flushes, then counted as dropped
LOG_WRITE_ATTEMPTS = max(1, int(os.getenv('LOG_WRITE_ATTEMPTS', '3')))

# Database configuration
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv(
    'DATABASE_URL',
    'postgresql+psycopg2://api_tracker:password@localhost:5432/api_tracker'
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = int(os.getenv('MAX_CONTENT_LENGTH', str(1024 * 1024)))

# Initialize database
db = SQLAlchemy(app)

# AWS CloudWatch configuration
cloudwatch_logs = None
log_group_name = os.getenv('CLOUDWATCH_LOG_GROUP', 'api-behavior-tracker')
log_stream_name = os.getenv('CLOUDWATCH_LOG_STREAM', 'api-requests')

# Initialize CloudWatch if AWS credentials are available
try:
    if os.getenv('AWS_ACCESS_KEY_ID') and os.getenv('AWS_SECRET_ACCESS_KEY'):
        cloudwatch_logs = boto3.client(
            'logs',
            region_name=os.getenv('AWS_REGION', 'us-east-1')
        )
        # Create log group if it doesn't exist
        try:
            cloudwatch_logs.create_log_group(logGroupName=log_group_name)
        except ClientError as e:
            if e.response['Error']['Code'] != 'ResourceAlreadyExistsException':
                raise
except Exception as e:
    print("CloudWatch initialization warning: %s", e)

# In-memory sequence token for CloudWatch (used if API returns InvalidSequenceTokenException)
_cloudwatch_sequence_token = None


def _put_cloudwatch_log(method, endpoint, status_code, latency_ms):
    """Send a single log event to CloudWatch; handles sequence token for older APIs."""
    global _cloudwatch_sequence_token
    payload = {
        "logGroupName": log_group_name,
        "logStreamName": log_stream_name,
        "logEvents": [{
            "timestamp": int(time.time() * 1000),
            "message": f"{method} {endpoint} - {status_code} - {latency_ms:.2f}ms"
        }]
    }
    if _cloudwatch_sequence_token:
        payload["sequenceToken"] = _cloudwatch_sequence_token
    try:
        resp = cloudwatch_logs.put_log_events(**payload)
        _cloudwatch_sequence_token = resp.get("nextSequenceToken")
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidSequenceTokenException":
            token = e.response.get("Error", {}).get("expectedSequenceToken")
            if token:
                _cloudwatch_sequence_token = token
                payload["sequenceToken"] = token
                resp = cloudwatch_logs.put_log_events(**payload)
                _cloudwatch_sequence_token = resp.get("nextSequenceToken")
                return
        raise

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# Database Models
class Project(db.Model):
    """A customer app that reports its API traffic. The API key is stored hashed."""
    __tablename__ = 'projects'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    key_prefix = db.Column(db.String(12), nullable=False)
    key_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
    is_active = db.Column(db.Boolean, nullable=False, default=True)


class APIRequest(db.Model):
    """Model to store API request logs"""
    __tablename__ = 'api_requests'
    
    id = db.Column(db.Integer, primary_key=True)
    # NULL = the tracker's own traffic; otherwise the project that reported it
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True, index=True)
    endpoint = db.Column(db.String(500), nullable=False, index=True)
    method = db.Column(db.String(10), nullable=False, index=True)
    status_code = db.Column(db.Integer, nullable=False, index=True)
    latency_ms = db.Column(db.Float, nullable=False)
    timestamp = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), index=True)
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.String(500))
    
    def to_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'endpoint': self.endpoint,
            'method': self.method,
            'status_code': self.status_code,
            'latency_ms': self.latency_ms,
            'timestamp': self.timestamp.isoformat(),
            'ip_address': self.ip_address,
            'user_agent': self.user_agent
        }


# Lazy DB init flag (avoids startup failure when DB not ready in K8s)
_db_initialized = False

# One queue + worker per process (Gunicorn workers each have their own)
_log_queue = queue.Queue(maxsize=LOG_QUEUE_MAX)
_pending = []
_retry_batches = []  # [(failed_attempts, records)], guarded by _pending_lock
_pending_lock = threading.Lock()
_counts_lock = threading.Lock()
_worker_lock = threading.Lock()
_write_lock = threading.Lock()
_stop_event = threading.Event()
_worker_started = False
_worker_thread = None
_dropped_count = 0
_total_written_count = 0


def require_api_key(view):
    """Require X-API-Key; 503 if unset, 401 if missing/wrong (same message)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        configured = os.getenv('ANALYTICS_API_KEY') or ''
        if not configured:
            return jsonify({'error': 'ANALYTICS_API_KEY is not configured'}), 503
        provided = request.headers.get('X-API-Key') or ''
        try:
            ok = hmac.compare_digest(provided, configured)
        except (TypeError, ValueError):
            ok = False
        if not ok:
            return jsonify({'error': 'unauthorized'}), 401
        return view(*args, **kwargs)
    return wrapped


def _should_skip_logging(path):
    """True if this path is in SKIP_LOG_PATHS (exact or prefix) or is browser noise."""
    if path in BROWSER_NOISE_PATHS or path.startswith(BROWSER_NOISE_PREFIXES):
        return True
    for skipped in SKIP_LOG_PATHS:
        if path == skipped or path.startswith(skipped + '/'):
            return True
    return False


def _drain_queue():
    """Take all currently queued records (non-blocking)."""
    items = []
    while True:
        try:
            items.append(_log_queue.get_nowait())
        except queue.Empty:
            break
    return items


def _write_batch(records):
    """Insert a batch into Postgres and optionally send CloudWatch events."""
    global _total_written_count
    if not records:
        return
    with app.app_context():
        db.session.bulk_insert_mappings(APIRequest, records)
        db.session.commit()
    with _counts_lock:
        _total_written_count += len(records)
    if cloudwatch_logs:
        for rec in records:
            try:
                _put_cloudwatch_log(
                    rec['method'], rec['endpoint'],
                    rec['status_code'], rec['latency_ms']
                )
            except Exception as e:
                logger.warning("Failed to log to CloudWatch: %s", e)


def _write_or_retry(records, failed_attempts=0):
    """Insert a batch; on failure keep it for a later retry, or count it as dropped
    once it has failed LOG_WRITE_ATTEMPTS times. Returns True if written."""
    global _dropped_count
    with _write_lock:
        try:
            _write_batch(records)
            return True
        except Exception:
            logger.exception("Log batch insert failed (%d records)", len(records))
            try:
                with app.app_context():
                    db.session.rollback()
            except Exception:
                pass
    failed_attempts += 1
    if failed_attempts >= LOG_WRITE_ATTEMPTS:
        with _counts_lock:
            _dropped_count += len(records)
        logger.error("Giving up on %d log records after %d attempts",
                     len(records), failed_attempts)
    else:
        with _pending_lock:
            _retry_batches.append((failed_attempts, records))
    return False


def _retry_failed_batches():
    """Try every batch that failed earlier once more."""
    with _pending_lock:
        batches = list(_retry_batches)
        _retry_batches.clear()
    for failed_attempts, records in batches:
        _write_or_retry(records, failed_attempts)


def flush_logs():
    """Write everything currently queued/pending immediately (tests + shutdown)."""
    _retry_failed_batches()
    with _pending_lock:
        records = list(_pending)
        _pending.clear()
    records.extend(_drain_queue())
    if records:
        _write_or_retry(records)


def _log_worker():
    """Batch-write queued records every LOG_BATCH_SIZE or LOG_FLUSH_SECONDS."""
    last_flush = time.time()
    while not _stop_event.is_set():
        try:
            item = _log_queue.get(timeout=0.2)
            with _pending_lock:
                _pending.append(item)
        except queue.Empty:
            pass
        due = (time.time() - last_flush) >= LOG_FLUSH_SECONDS
        with _pending_lock:
            ready = _pending and (len(_pending) >= LOG_BATCH_SIZE or due)
            to_write = list(_pending) if ready else []
            if ready:
                _pending.clear()
        if due:
            _retry_failed_batches()
        if to_write:
            if not _write_or_retry(to_write):
                time.sleep(0.5)
            last_flush = time.time()
        elif due:
            last_flush = time.time()
    flush_logs()


def _ensure_log_worker():
    """Start the daemon worker once per process (lazy, Gunicorn-safe)."""
    global _worker_started, _worker_thread
    with _worker_lock:
        if _worker_started:
            return
        _worker_thread = threading.Thread(target=_log_worker, name='log-worker', daemon=True)
        _worker_thread.start()
        _worker_started = True


def _shutdown_logging():
    """Stop the worker and flush leftover records on process exit (atexit)."""
    _stop_event.set()
    if _worker_thread is not None:
        # Let the worker finish the batch it is holding before the final flush
        _worker_thread.join(timeout=5)
    flush_logs()


atexit.register(_shutdown_logging)

_previous_sigterm = None


def _handle_sigterm(signum, frame):
    """Pass SIGTERM on so the process still exits; atexit then flushes the logs."""
    if callable(_previous_sigterm):
        _previous_sigterm(signum, frame)  # e.g. Gunicorn's graceful worker stop
    elif _previous_sigterm != signal.SIG_IGN:
        raise SystemExit(0)


try:
    _previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
except (ValueError, OSError):
    pass


def reset_logging_state():
    """Drop queued records and reset counters (tests only)."""
    global _dropped_count, _total_written_count
    with _pending_lock:
        _pending.clear()
        _retry_batches.clear()
    _drain_queue()
    with _counts_lock:
        _dropped_count = 0
        _total_written_count = 0


def _fit(column, value):
    """Cut a string to its column length so one long value can't fail a whole batch."""
    if value is None:
        return None
    return value[:APIRequest.__table__.columns[column].type.length]


# Middleware to log all requests
@app.before_request
def log_request():
    """Log every incoming request"""
    global _db_initialized
    # Lazy DB init on first request (K8s-friendly: app can start before Postgres is ready)
    if not _db_initialized:
        try:
            db.create_all()
            _db_initialized = True
            logger.info("Database tables initialized")
        except Exception as e:
            logger.debug("Database not ready yet: %s", e)
    # Start the clock after setup so table creation isn't billed to this request
    request.start_time = time.perf_counter()


@app.after_request
def log_response(response):
    """Enqueue a log record; never wait on the database."""
    if _should_skip_logging(request.path):
        return response

    global _dropped_count
    try:
        start = getattr(request, 'start_time', time.perf_counter())
        latency_ms = (time.perf_counter() - start) * 1000
        endpoint = request.url_rule.rule if request.url_rule else 'unmatched'
        record = {
            'endpoint': _fit('endpoint', endpoint),
            'method': _fit('method', request.method),
            'status_code': response.status_code,
            'latency_ms': latency_ms,
            'timestamp': datetime.now(timezone.utc),
            'ip_address': _fit('ip_address', request.remote_addr),
            'user_agent': _fit('user_agent', request.headers.get('User-Agent', '')),
        }
        _ensure_log_worker()
        _log_queue.put_nowait(record)
    except queue.Full:
        with _counts_lock:
            _dropped_count += 1
        logger.warning("Log queue full; dropping record")
    except Exception:
        logger.exception("Failed to enqueue request log")

    return response


LANDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'landing')


@app.route('/', methods=['GET'])
def landing_page():
    """Serve the public marketing landing page."""
    return send_from_directory(LANDING_DIR, 'index.html')


@app.route('/dashboard', methods=['GET'])
def dashboard():
    """Serve the analytics dashboard HTML page."""
    return render_template('dashboard.html')


# Health check endpoint
@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now(timezone.utc).isoformat()
    }), 200


@app.route('/api/analytics/logger-status', methods=['GET'])
@require_api_key
def logger_status():
    """Queue depth and drop/write counters (not itself logged)."""
    with _pending_lock:
        pending = len(_pending) + sum(len(r) for _, r in _retry_batches)
    with _counts_lock:
        dropped = _dropped_count
        written = _total_written_count
    return jsonify({
        'queue_size': _log_queue.qsize() + pending,
        'dropped_count': dropped,
        'total_written_count': written,
    }), 200


# ---------------------------------------------------------------------------
# Projects + ingestion (lets other apps report their API traffic)
# ---------------------------------------------------------------------------
def _hash_key(key):
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def _admin_ok():
    """Constant-time check of the Bearer token against ADMIN_TOKEN (disabled if unset)."""
    if not ADMIN_TOKEN:
        return False
    auth = request.headers.get('Authorization', '')
    token = auth[7:] if auth.startswith('Bearer ') else ''
    return secrets.compare_digest(token, ADMIN_TOKEN)


@app.route('/api/projects', methods=['POST'])
def create_project():
    """Create a project and return its API key (shown once; only a hash is stored)."""
    if not _admin_ok():
        return jsonify({'error': 'admin authorization required'}), 401
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        return jsonify({'error': "'name' must be a non-empty string up to 100 chars"}), 400
    key = 'apt_' + secrets.token_urlsafe(32)
    project = Project(name=name.strip(), key_prefix=key[:8], key_hash=_hash_key(key))
    db.session.add(project)
    db.session.commit()
    return jsonify({
        'id': project.id,
        'name': project.name,
        'api_key': key,
        'note': 'Store this key now; it cannot be shown again.',
    }), 201


def _project_from_key():
    """Look up the active project for the X-API-Key header, or None."""
    key = request.headers.get('X-API-Key', '')
    if not key:
        return None
    return Project.query.filter_by(key_hash=_hash_key(key), is_active=True).first()


def _validate_event(ev, project_id, now):
    """Return (record, None) or (None, error message) for one ingest event."""
    if not isinstance(ev, dict):
        return None, 'event must be an object'
    endpoint = ev.get('endpoint')
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 500:
        return None, "'endpoint' must be a string of 1-500 chars"
    method = ev.get('method')
    if not isinstance(method, str) or method.upper() not in (
            'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
        return None, "'method' must be a valid HTTP method"
    status = ev.get('status_code')
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        return None, "'status_code' must be an integer 100-599"
    latency = ev.get('latency_ms')
    if (isinstance(latency, bool) or not isinstance(latency, (int, float))
            or not math.isfinite(latency) or latency < 0):
        return None, "'latency_ms' must be a non-negative number"
    ts = now
    if ev.get('timestamp') is not None:
        try:
            ts = _aware_utc(datetime.fromisoformat(str(ev['timestamp']).replace('Z', '+00:00')))
        except ValueError:
            return None, "'timestamp' must be ISO 8601"
        if ts > now + timedelta(seconds=INGEST_MAX_FUTURE_SECONDS):
            return None, "'timestamp' is in the future"
    ip = ev.get('ip_address')
    ua = ev.get('user_agent')
    return {
        'project_id': project_id,
        'endpoint': endpoint,
        'method': method.upper(),
        'status_code': status,
        'latency_ms': float(latency),
        'timestamp': ts,
        'ip_address': str(ip)[:45] if ip else None,
        'user_agent': str(ua)[:500] if ua else None,
    }, None


@app.route('/api/ingest', methods=['POST'])
def ingest():
    """Accept a batch of request events from a project's API (X-API-Key auth).

    Body: {"events": [{"endpoint","method","status_code","latency_ms",
                       "timestamp"?, "ip_address"?, "user_agent"?}, ...]}
    Valid events are queued for the same batch writer as the tracker's own logs.
    """
    global _dropped_count
    project = _project_from_key()
    if project is None:
        return jsonify({'error': 'invalid or missing X-API-Key'}), 401
    data = request.get_json(silent=True)
    events = data.get('events') if isinstance(data, dict) else None
    if not isinstance(events, list) or not events:
        return jsonify({'error': "body must be {'events': [ ... ]} with at least one event"}), 400
    if len(events) > INGEST_MAX_EVENTS:
        return jsonify({'error': f'at most {INGEST_MAX_EVENTS} events per request'}), 413

    now = datetime.now(timezone.utc)
    accepted, dropped, errors = 0, 0, []
    _ensure_log_worker()
    for i, ev in enumerate(events):
        record, err = _validate_event(ev, project.id, now)
        if err:
            errors.append({'index': i, 'error': err})
            continue
        try:
            _log_queue.put_nowait(record)
            accepted += 1
        except queue.Full:
            dropped += 1
    if dropped:
        with _counts_lock:
            _dropped_count += dropped
    if accepted == 0 and dropped:
        resp = jsonify({'accepted': 0, 'dropped': dropped, 'rejected': len(errors),
                        'errors': errors[:20], 'error': 'server busy, retry later'})
        resp.headers['Retry-After'] = '5'
        return resp, 503
    return jsonify({'accepted': accepted, 'dropped': dropped,
                    'rejected': len(errors), 'errors': errors[:20]}), 202


# Analytics Endpoints
def _scope(time_threshold):
    """Filters for the time window plus the optional ?project= scope.

    project omitted or 'all' -> all traffic; 'self' -> the tracker's own traffic;
    a project id -> that project's events.
    Returns (filters, None) or (None, error response).
    """
    filters = [APIRequest.timestamp >= time_threshold]
    raw = (request.args.get('project') or '').strip().lower()
    if raw in ('', 'all'):
        return filters, None
    if raw == 'self':
        return filters + [APIRequest.project_id.is_(None)], None
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return None, (jsonify({'error': "'project' must be a project id, 'self' or 'all'"}), 400)
    project_id = int(raw)
    if db.session.get(Project, project_id) is None:
        return None, (jsonify({'error': 'project not found'}), 404)
    return filters + [APIRequest.project_id == project_id], None


@app.route('/api/projects', methods=['GET'])
@require_api_key
def list_projects():
    """List projects for scoping analytics (never returns keys or hashes)."""
    projects = Project.query.order_by(Project.id).all()
    return jsonify({'projects': [
        {
            'id': p.id,
            'name': p.name,
            'key_prefix': p.key_prefix,
            'is_active': p.is_active,
            'created_at': _aware_utc(p.created_at).isoformat(),
        }
        for p in projects
    ]}), 200


def _count_where(condition):
    """COUNT of rows matching condition, as a SUM(CASE ...) usable next to COUNT(*)."""
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _percent(part, whole):
    """part / whole as a percentage rounded to 2 decimals (0.0 when whole is 0)."""
    return round(int(part or 0) * 100.0 / whole, 2) if whole else 0.0


def _parse_hours(default=24, max_hours=720):
    """Parse and clamp hours query param (max 30 days)."""
    hours = request.args.get('hours', default, type=int)
    return max(1, min(hours, max_hours))


@app.route('/api/analytics/most-used', methods=['GET'])
@require_api_key
def get_most_used_endpoints():
    """Get most frequently used endpoints"""
    limit = min(request.args.get('limit', 10, type=int), 1000)
    limit = max(1, limit)
    hours = _parse_hours()
    
    # Calculate time threshold
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err
    
    results = db.session.query(
        APIRequest.endpoint,
        APIRequest.method,
        func.count(APIRequest.id).label('count')
    ).filter(
        *scope
    ).group_by(
        APIRequest.endpoint,
        APIRequest.method
    ).order_by(
        desc('count')
    ).limit(limit).all()
    
    return jsonify({
        'timeframe_hours': hours,
        'results': [
            {
                'endpoint': r.endpoint,
                'method': r.method,
                'request_count': r.count
            }
            for r in results
        ]
    }), 200


@app.route('/api/analytics/error-rates', methods=['GET'])
@require_api_key
def get_error_rates():
    """Get error rates by endpoint"""
    hours = _parse_hours()
    
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err
    
    results = db.session.query(
        APIRequest.endpoint,
        APIRequest.method,
        func.count(APIRequest.id).label('total'),
        _count_where(APIRequest.status_code >= 400).label('errors'),
        _count_where(APIRequest.status_code >= 500).label('server_errors'),
    ).filter(
        *scope
    ).group_by(
        APIRequest.endpoint,
        APIRequest.method
    ).all()

    rows = [
        {
            'endpoint': r.endpoint,
            'method': r.method,
            'total_requests': int(r.total),
            'error_count': int(r.errors),
            'client_error_count': int(r.errors) - int(r.server_errors),
            'server_error_count': int(r.server_errors),
            'error_rate_percent': _percent(r.errors, r.total),
            'server_error_rate_percent': _percent(r.server_errors, r.total),
        }
        for r in results
    ]
    # Worst first; ties broken by volume, then name, so the order is stable
    rows.sort(key=lambda r: (-r['error_rate_percent'], -r['error_count'],
                             -r['total_requests'], r['endpoint'], r['method']))
    return jsonify({'timeframe_hours': hours, 'results': rows}), 200


def _round2(value):
    """Round a numeric value to 2 decimals; None → 0.0."""
    return round(float(value), 2) if value is not None else 0.0


def _pg_percentile(fraction):
    """PostgreSQL percentile_cont(fraction) WITHIN GROUP (ORDER BY latency_ms)."""
    return func.percentile_cont(fraction).within_group(APIRequest.latency_ms)


def _python_percentile(values, fraction):
    """Linear interpolation (same idea as percentile_cont) for SQLite tests."""
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return _round2(xs[0])
    k = (len(xs) - 1) * fraction
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    if lo == hi:
        return _round2(xs[lo])
    return _round2(xs[lo] * (hi - k) + xs[hi] * (k - lo))


def _is_postgres():
    return db.engine.dialect.name == 'postgresql'


@app.route('/api/analytics/response-times', methods=['GET'])
@require_api_key
def get_average_response_times():
    """Get average response times by endpoint"""
    hours = _parse_hours()
    
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err
    
    if _is_postgres():
        results = db.session.query(
            APIRequest.endpoint,
            APIRequest.method,
            func.avg(APIRequest.latency_ms).label('avg_latency'),
            func.min(APIRequest.latency_ms).label('min_latency'),
            func.max(APIRequest.latency_ms).label('max_latency'),
            func.count(APIRequest.id).label('request_count'),
            _pg_percentile(0.5).label('p50_latency'),
            _pg_percentile(0.95).label('p95_latency'),
        ).filter(
            *scope
        ).group_by(
            APIRequest.endpoint,
            APIRequest.method
        ).order_by(
            desc('avg_latency')
        ).all()
        rows = [
            {
                'endpoint': r.endpoint,
                'method': r.method,
                'avg_latency_ms': _round2(r.avg_latency),
                'min_latency_ms': _round2(r.min_latency),
                'max_latency_ms': _round2(r.max_latency),
                'request_count': r.request_count,
                'p50_latency': _round2(r.p50_latency),
                'p95_latency': _round2(r.p95_latency),
            }
            for r in results
        ]
    else:
        # SQLite has no percentile_cont — reuse avg/min/max SQL, percentiles in Python
        results = db.session.query(
            APIRequest.endpoint,
            APIRequest.method,
            func.avg(APIRequest.latency_ms).label('avg_latency'),
            func.min(APIRequest.latency_ms).label('min_latency'),
            func.max(APIRequest.latency_ms).label('max_latency'),
            func.count(APIRequest.id).label('request_count')
        ).filter(
            *scope
        ).group_by(
            APIRequest.endpoint,
            APIRequest.method
        ).order_by(
            desc('avg_latency')
        ).all()
        latencies = db.session.query(
            APIRequest.endpoint, APIRequest.method, APIRequest.latency_ms
        ).filter(*scope).all()
        by_key = {}
        for endpoint, method, latency in latencies:
            by_key.setdefault((endpoint, method), []).append(latency)
        rows = [
            {
                'endpoint': r.endpoint,
                'method': r.method,
                'avg_latency_ms': _round2(r.avg_latency),
                'min_latency_ms': _round2(r.min_latency),
                'max_latency_ms': _round2(r.max_latency),
                'request_count': r.request_count,
                'p50_latency': _python_percentile(by_key.get((r.endpoint, r.method), []), 0.5),
                'p95_latency': _python_percentile(by_key.get((r.endpoint, r.method), []), 0.95),
            }
            for r in results
        ]
    
    return jsonify({
        'timeframe_hours': hours,
        'results': rows
    }), 200


@app.route('/api/analytics/summary', methods=['GET'])
@require_api_key
def get_summary():
    """Get overall summary statistics"""
    hours = _parse_hours()
    
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err
    
    totals = db.session.query(
        func.count(APIRequest.id),
        _count_where(APIRequest.status_code >= 400),
        _count_where(APIRequest.status_code >= 500),
        func.avg(APIRequest.latency_ms),
        func.count(func.distinct(APIRequest.endpoint)),
    ).filter(*scope).one()
    total_requests = int(totals[0] or 0)
    error_count = int(totals[1] or 0)
    server_error_count = int(totals[2] or 0)
    avg_latency = totals[3]
    unique_endpoints = int(totals[4] or 0)
    
    # Overall p95 (Postgres percentile_cont; Python fallback on SQLite)
    if _is_postgres():
        p95_latency = db.session.query(
            _pg_percentile(0.95)
        ).filter(
            *scope
        ).scalar()
        p95_latency = _round2(p95_latency)
    else:
        lats = [row[0] for row in db.session.query(APIRequest.latency_ms).filter(
            *scope
        ).all()]
        p95_latency = _python_percentile(lats, 0.95)
    
    return jsonify({
        'timeframe_hours': hours,
        'summary': {
            'total_requests': total_requests,
            'error_count': error_count,
            'error_rate_percent': _percent(error_count, total_requests),
            'client_error_count': error_count - server_error_count,
            'server_error_count': server_error_count,
            'server_error_rate_percent': _percent(server_error_count, total_requests),
            'avg_latency_ms': _round2(avg_latency),
            'unique_endpoints': unique_endpoints,
            'p95_latency': p95_latency
        }
    }), 200


def _aware_utc(dt):
    """Normalize a datetime to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _align_bucket(dt, hours):
    """Snap dt to hour (if hours > 24) or 5-minute (if hours <= 24)."""
    dt = _aware_utc(dt).replace(second=0, microsecond=0)
    if hours > 24:
        return dt.replace(minute=0)
    return dt.replace(minute=(dt.minute // 5) * 5)


def _pg_bucket_column(hours):
    """PostgreSQL bucket start: the timestamp floored to 1 hour or 5 minutes.

    Computed on epoch seconds so it is the same in every session timezone.
    (date_trunc follows the session TimeZone, which in half-hour zones such as
    Asia/Kolkata would start hours at :30 UTC and file events under the wrong hour.)
    """
    step = 3600 if hours > 24 else 300
    epoch = func.extract('epoch', APIRequest.timestamp)
    return func.to_timestamp(func.floor(epoch / step) * step)


@app.route('/api/analytics/timeseries', methods=['GET'])
@require_api_key
def get_timeseries():
    """Request counts per time bucket (hourly or 5-minute)."""
    hours = _parse_hours()
    now = datetime.now(timezone.utc)
    time_threshold = now - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err

    if _is_postgres():
        bucket_col = _pg_bucket_column(hours)
        grouped = db.session.query(
            bucket_col.label('bucket'),
            func.count(APIRequest.id).label('total'),
            _count_where(APIRequest.status_code >= 400).label('errors'),
            _count_where(APIRequest.status_code >= 500).label('server_errors'),
        ).filter(
            *scope
        ).group_by(
            bucket_col
        ).all()
        counts = {
            _align_bucket(row.bucket, hours): {
                'total': int(row.total),
                'errors': int(row.errors),
                'server_errors': int(row.server_errors),
            }
            for row in grouped if row.bucket is not None
        }
    else:
        # SQLite has no to_timestamp: group in Python
        raw = db.session.query(APIRequest.timestamp, APIRequest.status_code).filter(
            *scope
        ).all()
        counts = {}
        for ts, status in raw:
            key = _align_bucket(ts, hours)
            slot = counts.setdefault(key, {'total': 0, 'errors': 0, 'server_errors': 0})
            slot['total'] += 1
            if status >= 400:
                slot['errors'] += 1
            if status >= 500:
                slot['server_errors'] += 1

    if not counts:
        return jsonify({'timeframe_hours': hours, 'results': []}), 200

    step = timedelta(hours=1) if hours > 24 else timedelta(minutes=5)
    t = _align_bucket(time_threshold, hours)
    end = _align_bucket(now, hours)
    results = []
    while t <= end:
        slot = counts.get(t, {'total': 0, 'errors': 0, 'server_errors': 0})
        results.append({
            'bucket': t.isoformat(),
            'total': slot['total'],
            'errors': slot['errors'],
            'server_errors': slot['server_errors'],
        })
        t += step

    return jsonify({'timeframe_hours': hours, 'results': results}), 200


@app.route('/api/requests', methods=['GET'])
@require_api_key
def get_recent_requests():
    """Get recent API requests"""
    limit = min(request.args.get('limit', 100, type=int), 1000)
    limit = max(1, limit)
    hours = _parse_hours(default=1)
    
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    scope, err = _scope(time_threshold)
    if err:
        return err
    
    requests = APIRequest.query.filter(
        *scope
    ).order_by(
        desc(APIRequest.timestamp)
    ).limit(limit).all()
    
    return jsonify({
        'count': len(requests),
        'requests': [r.to_dict() for r in requests]
    }), 200


if __name__ == '__main__':
    # Run the app
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG') == '1'
    app.run(host='0.0.0.0', port=port, debug=debug)
