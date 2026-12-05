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
import json
import math
import queue
import secrets
import signal
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from functools import wraps
from urllib.parse import urlparse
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
    '/api/alerts',
    '/api/uptime',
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
def _database_url():
    """DATABASE_URL, accepting the postgres:// form some hosts hand out (SQLAlchemy needs postgresql://)."""
    url = os.getenv('DATABASE_URL', 'postgresql+psycopg2://api_tracker:password@localhost:5432/api_tracker')
    if url.startswith('postgres://'):
        url = 'postgresql://' + url[len('postgres://'):]
    return url


app.config['SQLALCHEMY_DATABASE_URI'] = _database_url()
# Hosted databases drop idle connections; check before use instead of failing a request
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True, 'pool_recycle': 300}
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
        records = _without_deleted_projects(records)
        if not records:
            return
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


def _without_deleted_projects(records):
    """Drop records whose project was deleted after they were queued. Their foreign key
    would otherwise fail the insert of the whole batch, other projects' records included."""
    global _dropped_count
    ids = {r['project_id'] for r in records if r.get('project_id') is not None}
    if not ids:
        return records
    existing = {row[0] for row in db.session.query(Project.id).filter(Project.id.in_(ids)).all()}
    if existing == ids:
        return records
    kept = [r for r in records if r.get('project_id') is None or r['project_id'] in existing]
    with _counts_lock:
        _dropped_count += len(records) - len(kept)
    return kept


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
    _ensure_alert_worker()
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
    key = _new_project_key()
    project = Project(name=name.strip(), key_prefix=key[:8], key_hash=_hash_key(key))
    db.session.add(project)
    db.session.commit()
    return jsonify({
        'id': project.id,
        'name': project.name,
        'api_key': key,
        'note': 'Store this key now; it cannot be shown again.',
    }), 201


def _new_project_key():
    return 'apt_' + secrets.token_urlsafe(32)


def _project_from_key():
    """The project (active or not) for the X-API-Key header, or None."""
    key = request.headers.get('X-API-Key', '')
    if not key:
        return None
    return Project.query.filter_by(key_hash=_hash_key(key)).first()


def _project_to_dict(project, last_event_at=None):
    return {
        'id': project.id,
        'name': project.name,
        'key_prefix': project.key_prefix,
        'is_active': project.is_active,
        'created_at': _aware_utc(project.created_at).isoformat(),
        'last_event_at': _aware_utc(last_event_at).isoformat() if last_event_at else None,
    }


def _last_event_times(project_ids=None):
    """{project_id: newest event timestamp} for the given projects (all when None)."""
    query = db.session.query(APIRequest.project_id, func.max(APIRequest.timestamp)).filter(
        APIRequest.project_id.isnot(None))
    if project_ids is not None:
        query = query.filter(APIRequest.project_id.in_(project_ids))
    return dict(query.group_by(APIRequest.project_id).all())


def _get_project_or_404(project_id):
    project = db.session.get(Project, project_id)
    if project is None:
        return None, (jsonify({'error': 'project not found'}), 404)
    return project, None


@app.route('/api/projects/<int:project_id>', methods=['PATCH'])
def update_project(project_id):
    """Rename a project, or deactivate it (its key stops working) / reactivate it."""
    if not _admin_ok():
        return jsonify({'error': 'admin authorization required'}), 401
    project, err = _get_project_or_404(project_id)
    if err:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({'error': "body must be a JSON object with 'name' and/or 'is_active'"}), 400
    unknown = sorted(set(data) - {'name', 'is_active'})
    if unknown:
        return jsonify({'error': f"unknown field(s): {', '.join(unknown)}"}), 400
    if 'name' in data:
        name = data['name']
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            return jsonify({'error': "'name' must be a non-empty string up to 100 chars"}), 400
        project.name = name.strip()
    if 'is_active' in data:
        if not isinstance(data['is_active'], bool):
            return jsonify({'error': "'is_active' must be true or false"}), 400
        project.is_active = data['is_active']
    db.session.commit()
    last = _last_event_times([project.id]).get(project.id)
    return jsonify(_project_to_dict(project, last)), 200


@app.route('/api/projects/<int:project_id>/rotate-key', methods=['POST'])
def rotate_project_key(project_id):
    """Issue a new key for a project. The old key stops working at once."""
    if not _admin_ok():
        return jsonify({'error': 'admin authorization required'}), 401
    project, err = _get_project_or_404(project_id)
    if err:
        return err
    key = _new_project_key()
    project.key_prefix = key[:8]
    project.key_hash = _hash_key(key)
    db.session.commit()
    return jsonify({
        'id': project.id,
        'name': project.name,
        'api_key': key,
        'key_prefix': project.key_prefix,
        'note': 'Store this key now; it cannot be shown again. The previous key no longer works.',
    }), 200


@app.route('/api/projects/<int:project_id>', methods=['DELETE'])
def delete_project(project_id):
    """Delete a project with all its events and the alert rules scoped to it."""
    if not _admin_ok():
        return jsonify({'error': 'admin authorization required'}), 401
    project, err = _get_project_or_404(project_id)
    if err:
        return err
    rule_ids = [r.id for r in AlertRule.query.filter_by(scope=str(project_id)).all()]
    if rule_ids:
        AlertEvent.query.filter(AlertEvent.rule_id.in_(rule_ids)).delete(synchronize_session=False)
        AlertRule.query.filter(AlertRule.id.in_(rule_ids)).delete(synchronize_session=False)
    deleted_events = APIRequest.query.filter_by(project_id=project_id).delete(
        synchronize_session=False)
    db.session.delete(project)
    db.session.commit()
    return jsonify({
        'deleted': True,
        'id': project_id,
        'deleted_events': deleted_events,
        'deleted_alert_rules': len(rule_ids),
    }), 200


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
    if not project.is_active:
        return jsonify({'error': 'this project is deactivated; events are not accepted'}), 403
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
def _normalize_scope(raw):
    """Validate a project scope value. Returns (scope, None) or (None, (message, status)).

    '' or 'all' -> 'all'; 'self' -> the tracker's own traffic; digits -> an existing project id.
    """
    raw = ('' if raw is None else str(raw)).strip().lower()
    if raw in ('', 'all'):
        return 'all', None
    if raw == 'self':
        return 'self', None
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return None, ("'project' must be a project id, 'self' or 'all'", 400)
    if db.session.get(Project, int(raw)) is None:
        return None, ('project not found', 404)
    return str(int(raw)), None


def _scope_filters(scope, time_threshold):
    """Filters for a normalized scope plus the time window."""
    filters = [APIRequest.timestamp >= time_threshold]
    if scope == 'self':
        filters.append(APIRequest.project_id.is_(None))
    elif scope != 'all':
        filters.append(APIRequest.project_id == int(scope))
    return filters


def _scope(time_threshold):
    """Filters for the time window plus the optional ?project= scope.

    project omitted or 'all' -> all traffic; 'self' -> the tracker's own traffic;
    a project id -> that project's events.
    Returns (filters, None) or (None, error response).
    """
    scope, err = _normalize_scope(request.args.get('project'))
    if err:
        return None, (jsonify({'error': err[0]}), err[1])
    return _scope_filters(scope, time_threshold), None


@app.route('/api/projects', methods=['GET'])
@require_api_key
def list_projects():
    """List projects for scoping analytics (never returns keys or hashes)."""
    projects = Project.query.order_by(Project.id).all()
    last = _last_event_times() if projects else {}
    return jsonify({'projects': [_project_to_dict(p, last.get(p.id)) for p in projects]}), 200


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


# ---------------------------------------------------------------------------
# Alerts: rules checked in the background; webhook on firing and on recovery
# ---------------------------------------------------------------------------
# Seconds between background checks; 0 turns the checker off (use POST /api/alerts/check)
ALERT_CHECK_SECONDS = float(os.getenv('ALERT_CHECK_SECONDS', '60'))
ALERT_WEBHOOK_TIMEOUT = float(os.getenv('ALERT_WEBHOOK_TIMEOUT', '5'))

# metric -> (label, unit)
ALERT_METRICS = {
    'server_error_rate': ('5xx rate', '%'),
    'error_rate': ('Error rate', '%'),
    'p95_latency': ('p95 latency', 'ms'),
    'avg_latency': ('Avg latency', 'ms'),
    # Fires when FEWER than threshold requests arrive: catches an API that is down
    # or a client that stopped reporting (other metrics need traffic to fire)
    'no_traffic': ('Requests', 'requests'),
}
# Metrics that fire when the value drops below the threshold instead of above it
ALERT_BELOW_METRICS = {'no_traffic'}


def _breaches(metric, value, threshold):
    return value < threshold if metric in ALERT_BELOW_METRICS else value > threshold


def _project_inactive(scope):
    """True if scope is a project id whose project is deactivated (it is expected to be quiet)."""
    if scope in ('all', 'self'):
        return False
    project = db.session.get(Project, int(scope))
    return project is not None and not project.is_active


class AlertRule(db.Model):
    """Fire when a metric over the last window_minutes goes above threshold."""
    __tablename__ = 'alert_rules'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    scope = db.Column(db.String(20), nullable=False, default='all')  # 'all' | 'self' | project id
    metric = db.Column(db.String(30), nullable=False)
    threshold = db.Column(db.Float, nullable=False)
    window_minutes = db.Column(db.Integer, nullable=False, default=5)
    min_requests = db.Column(db.Integer, nullable=False, default=20)
    webhook_url = db.Column(db.String(1000), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    state = db.Column(db.String(10), nullable=False, default='ok')  # 'ok' | 'firing'
    last_value = db.Column(db.Float, nullable=True)
    last_request_count = db.Column(db.Integer, nullable=True)
    last_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_changed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))


class AlertEvent(db.Model):
    """A rule changing state (firing or resolved), and whether its webhook was delivered."""
    __tablename__ = 'alert_events'

    id = db.Column(db.Integer, primary_key=True)
    rule_id = db.Column(db.Integer, db.ForeignKey('alert_rules.id'), nullable=False, index=True)
    state = db.Column(db.String(10), nullable=False)  # 'firing' | 'resolved'
    value = db.Column(db.Float, nullable=False)
    threshold = db.Column(db.Float, nullable=False)
    request_count = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True,
                           default=lambda: datetime.now(timezone.utc))
    delivered = db.Column(db.Boolean, nullable=True)  # None = rule has no webhook
    delivery_error = db.Column(db.String(300), nullable=True)


def _alert_measure(rule, now):
    """(value, request_count) for the rule's window; value is None below min_requests."""
    filters = _scope_filters(rule.scope, now - timedelta(minutes=rule.window_minutes))
    total, errors, server_errors, avg = db.session.query(
        func.count(APIRequest.id),
        _count_where(APIRequest.status_code >= 400),
        _count_where(APIRequest.status_code >= 500),
        func.avg(APIRequest.latency_ms),
    ).filter(*filters).one()
    total = int(total or 0)
    if rule.metric == 'no_traffic':
        # min_requests does not apply: few requests is exactly what this rule looks for
        return (None if _project_inactive(rule.scope) else float(total)), total
    if total == 0 or total < rule.min_requests:
        return None, total
    if rule.metric == 'server_error_rate':
        return _percent(server_errors, total), total
    if rule.metric == 'error_rate':
        return _percent(errors, total), total
    if rule.metric == 'avg_latency':
        return _round2(avg), total
    if _is_postgres():
        return _round2(db.session.query(_pg_percentile(0.95)).filter(*filters).scalar()), total
    lats = [row[0] for row in db.session.query(APIRequest.latency_ms).filter(*filters).all()]
    return _python_percentile(lats, 0.95), total


def _scope_name(scope):
    if scope == 'all':
        return 'All traffic'
    if scope == 'self':
        return 'This tracker'
    project = db.session.get(Project, int(scope))
    return project.name if project else f'Project {scope}'


def _fmt_value(value, unit):
    if unit == '%':
        return f'{value:g}%'
    if unit == 'requests':
        n = int(value)
        return f"{n} request{'' if n == 1 else 's'}"
    return f'{value:g} ms'


def _alert_payload(rule, event):
    """JSON body for the webhook. 'text' makes it work as a Slack/Discord-style message."""
    label, unit = ALERT_METRICS[rule['metric']]
    firing = event['state'] == 'firing'
    icon, word = ('🔴', 'FIRING') if firing else ('✅', 'RESOLVED')
    head = f"{icon} {word}: {rule['name']} ({rule['scope_name']}). "
    window = f"the last {rule['window_minutes']} min"
    if rule['metric'] == 'no_traffic':
        count = _fmt_value(event['value'], unit)
        if firing:
            text = (head + f"Only {count} in {window}, expected at least "
                    f"{_fmt_value(event['threshold'], unit)}. The API may be down or "
                    f"no longer reporting.")
        else:
            text = head + f"Traffic is back: {count} in {window}."
    else:
        below = rule['metric'] in ALERT_BELOW_METRICS
        op = ('<' if below else '>') if firing else ('≥' if below else '≤')
        text = (head + f"{label} {_fmt_value(event['value'], unit)} {op} "
                f"{_fmt_value(event['threshold'], unit)} over {window} "
                f"({event['request_count']} requests)")
    return {
        'text': text,
        'content': text,  # Discord
        'alert': {
            'rule_id': rule['id'],
            'name': rule['name'],
            'state': event['state'],
            'metric': rule['metric'],
            'direction': 'below' if rule['metric'] in ALERT_BELOW_METRICS else 'above',
            'value': event['value'],
            'threshold': event['threshold'],
            'unit': unit,
            'window_minutes': rule['window_minutes'],
            'project': rule['scope'],
            'project_name': rule['scope_name'],
            'request_count': event['request_count'],
            'at': event['at'],
        },
    }


def _post_webhook(url, payload):
    """POST JSON; returns (delivered, error message or None). Never raises."""
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST', headers={
        'Content-Type': 'application/json',
        'User-Agent': 'api-behavior-tracker-alerts',
    })
    try:
        with urllib.request.urlopen(req, timeout=ALERT_WEBHOOK_TIMEOUT) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f'HTTP {resp.status}'
    except urllib.error.HTTPError as e:
        return False, f'HTTP {e.code}'
    except Exception as e:  # timeouts, DNS, refused connections...
        return False, str(e)[:300] or e.__class__.__name__


def evaluate_alerts(now=None):
    """Check every active rule once. Returns the events created (as dicts).

    A state change is claimed with UPDATE ... WHERE state = <old state>, so when
    several processes check at once only one records it and sends the webhook.
    """
    now = now or datetime.now(timezone.utc)
    created = []
    with app.app_context():
        for rule in AlertRule.query.filter_by(is_active=True).order_by(AlertRule.id).all():
            try:
                value, count = _alert_measure(rule, now)
                prev = rule.state
                new = prev if value is None else (
                    'firing' if _breaches(rule.metric, value, rule.threshold) else 'ok')
                snapshot = {
                    'id': rule.id, 'name': rule.name, 'metric': rule.metric,
                    'scope': rule.scope, 'scope_name': _scope_name(rule.scope),
                    'window_minutes': rule.window_minutes, 'webhook_url': rule.webhook_url,
                }
                AlertRule.query.filter_by(id=rule.id).update(
                    {'last_value': value, 'last_request_count': count, 'last_checked_at': now},
                    synchronize_session=False)
                event = None
                if new != prev:
                    won = AlertRule.query.filter_by(id=rule.id, state=prev).update(
                        {'state': new, 'last_changed_at': now}, synchronize_session=False) == 1
                    if won:
                        event = AlertEvent(rule_id=rule.id,
                                           state='firing' if new == 'firing' else 'resolved',
                                           value=value, threshold=rule.threshold,
                                           request_count=count, created_at=now)
                        db.session.add(event)
                db.session.commit()
            except Exception:
                logger.exception("Alert check failed for rule %s", rule.id)
                db.session.rollback()
                continue
            if event is None:
                continue
            info = {'id': event.id, 'state': event.state, 'value': event.value,
                    'threshold': event.threshold, 'request_count': event.request_count,
                    'at': now.isoformat()}
            if snapshot['webhook_url']:
                delivered, error = _post_webhook(snapshot['webhook_url'],
                                                 _alert_payload(snapshot, info))
                AlertEvent.query.filter_by(id=event.id).update(
                    {'delivered': delivered, 'delivery_error': error}, synchronize_session=False)
                db.session.commit()
                info.update(delivered=delivered, delivery_error=error)
                if not delivered:
                    logger.warning("Alert webhook for rule %s failed: %s", rule.id, error)
            created.append(dict(info, rule_id=snapshot['id'], name=snapshot['name']))
    return created


_alert_thread = None


def _alert_worker():
    """Alert rules every ALERT_CHECK_SECONDS; uptime checks that are due, on a shorter tick."""
    uptime_tick = min(ALERT_CHECK_SECONDS, UPTIME_TICK_SECONDS)
    next_alerts = time.monotonic() + ALERT_CHECK_SECONDS
    next_uptime = time.monotonic() + uptime_tick
    while not _stop_event.wait(max(0.0, min(next_alerts, next_uptime) - time.monotonic())):
        now = time.monotonic()
        if now >= next_alerts:
            next_alerts = now + ALERT_CHECK_SECONDS
            try:
                evaluate_alerts()
            except Exception:
                logger.exception("Alert check failed")
        if now >= next_uptime:
            next_uptime = now + uptime_tick
            try:
                run_uptime_checks()
            except Exception:
                logger.exception("Uptime check failed")


def _ensure_alert_worker():
    """Start the background checker once per process (lazy, like the log worker)."""
    global _alert_thread
    if ALERT_CHECK_SECONDS <= 0 or _alert_thread is not None:
        return
    with _worker_lock:
        if _alert_thread is None:
            _alert_thread = threading.Thread(target=_alert_worker, name='alert-checker', daemon=True)
            _alert_thread.start()


def _webhook_host(url):
    return urlparse(url).hostname if url else None


def _rule_to_dict(rule):
    label, unit = ALERT_METRICS.get(rule.metric, (rule.metric, ''))
    return {
        'id': rule.id,
        'name': rule.name,
        'project': rule.scope,
        'project_name': _scope_name(rule.scope),
        'metric': rule.metric,
        'metric_label': label,
        'unit': unit,
        'direction': 'below' if rule.metric in ALERT_BELOW_METRICS else 'above',
        'threshold': rule.threshold,
        'window_minutes': rule.window_minutes,
        'min_requests': rule.min_requests,
        'is_active': rule.is_active,
        'state': rule.state if rule.is_active else 'paused',
        'last_value': rule.last_value,
        'last_request_count': rule.last_request_count,
        'last_checked_at': _aware_utc(rule.last_checked_at).isoformat() if rule.last_checked_at else None,
        'last_changed_at': _aware_utc(rule.last_changed_at).isoformat() if rule.last_changed_at else None,
        # Webhook URLs are secrets (anyone holding one can post to the channel): host only
        'webhook_host': _webhook_host(rule.webhook_url),
        'created_at': _aware_utc(rule.created_at).isoformat(),
    }


def _is_number(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _is_int(v):
    return not isinstance(v, bool) and isinstance(v, int)


def _parse_rule(data, existing=None):
    """Validate a create (existing=None) or partial update. Returns (fields, None) or (None, (msg, status))."""
    if not isinstance(data, dict):
        return None, ('body must be a JSON object', 400)
    allowed = {'name', 'project', 'metric', 'threshold', 'window_minutes',
               'min_requests', 'webhook_url', 'is_active'}
    unknown = sorted(set(data) - allowed)
    if unknown:
        return None, (f"unknown field(s): {', '.join(unknown)}", 400)
    if existing is None:
        missing = [f for f in ('name', 'metric', 'threshold') if f not in data]
        if missing:
            return None, (f"missing field(s): {', '.join(missing)}", 400)
    out = {}
    if 'name' in data:
        name = data['name']
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            return None, ("'name' must be a non-empty string up to 100 chars", 400)
        out['name'] = name.strip()
    if 'metric' in data:
        if data['metric'] not in ALERT_METRICS:
            return None, (f"'metric' must be one of: {', '.join(ALERT_METRICS)}", 400)
        out['metric'] = data['metric']
    if 'threshold' in data:
        if not _is_number(data['threshold']) or data['threshold'] < 0:
            return None, ("'threshold' must be a non-negative number", 400)
        out['threshold'] = float(data['threshold'])
    metric = out.get('metric', existing.metric if existing else None)
    threshold = out.get('threshold', existing.threshold if existing else None)
    if ALERT_METRICS[metric][1] == '%' and threshold > 100:
        return None, ("'threshold' for a rate is a percentage (0-100)", 400)
    if metric == 'no_traffic' and (threshold < 1 or threshold != int(threshold)):
        return None, ("'threshold' for no_traffic is a whole number of requests (at least 1); "
                      "the rule fires when fewer arrive", 400)
    if 'window_minutes' in data:
        if not _is_int(data['window_minutes']) or not 1 <= data['window_minutes'] <= 1440:
            return None, ("'window_minutes' must be an integer 1-1440", 400)
        out['window_minutes'] = data['window_minutes']
    if 'min_requests' in data:
        if not _is_int(data['min_requests']) or not 1 <= data['min_requests'] <= 1_000_000:
            return None, ("'min_requests' must be an integer 1-1000000", 400)
        out['min_requests'] = data['min_requests']
    if 'project' in data:
        scope, err = _normalize_scope(data['project'])
        if err:
            return None, err
        out['scope'] = scope
    if 'webhook_url' in data:
        url = data['webhook_url']
        if url in (None, ''):
            out['webhook_url'] = None
        else:
            parsed = urlparse(url) if isinstance(url, str) else None
            if (parsed is None or parsed.scheme not in ('http', 'https')
                    or not parsed.hostname or len(url) > 1000):
                return None, ("'webhook_url' must be an http(s) URL up to 1000 chars", 400)
            out['webhook_url'] = url
    if 'is_active' in data:
        if not isinstance(data['is_active'], bool):
            return None, ("'is_active' must be true or false", 400)
        out['is_active'] = data['is_active']
    return out, None


def _admin_required():
    return jsonify({'error': 'admin authorization required'}), 401


@app.route('/api/alerts', methods=['GET'])
@require_api_key
def list_alerts():
    """Alert rules and their current state (webhook URLs are never returned)."""
    rules = [_rule_to_dict(r) for r in AlertRule.query.order_by(AlertRule.id).all()]
    return jsonify({
        'firing_count': sum(1 for r in rules if r['state'] == 'firing'),
        'check_seconds': ALERT_CHECK_SECONDS,  # 0 = background checks are off
        'rules': rules,
    }), 200


@app.route('/api/alerts/events', methods=['GET'])
@require_api_key
def list_alert_events():
    """Most recent firing/resolved events, newest first."""
    limit = max(1, min(request.args.get('limit', 20, type=int), 200))
    rows = db.session.query(AlertEvent, AlertRule.name).join(
        AlertRule, AlertRule.id == AlertEvent.rule_id
    ).order_by(desc(AlertEvent.created_at), desc(AlertEvent.id)).limit(limit).all()
    return jsonify({'events': [
        {
            'id': e.id,
            'rule_id': e.rule_id,
            'rule_name': name,
            'state': e.state,
            'value': e.value,
            'threshold': e.threshold,
            'request_count': e.request_count,
            'created_at': _aware_utc(e.created_at).isoformat(),
            'delivered': e.delivered,
            'delivery_error': e.delivery_error,
        }
        for e, name in rows
    ]}), 200


@app.route('/api/alerts', methods=['POST'])
def create_alert():
    if not _admin_ok():
        return _admin_required()
    fields, err = _parse_rule(request.get_json(silent=True))
    if err:
        return jsonify({'error': err[0]}), err[1]
    rule = AlertRule(**fields)
    db.session.add(rule)
    db.session.commit()
    return jsonify(_rule_to_dict(rule)), 201


@app.route('/api/alerts/<int:rule_id>', methods=['PATCH'])
def update_alert(rule_id):
    if not _admin_ok():
        return _admin_required()
    rule = db.session.get(AlertRule, rule_id)
    if rule is None:
        return jsonify({'error': 'alert not found'}), 404
    fields, err = _parse_rule(request.get_json(silent=True), existing=rule)
    if err:
        return jsonify({'error': err[0]}), err[1]
    for key, value in fields.items():
        setattr(rule, key, value)
    if fields.get('is_active') is False:
        # Pausing forgets the current state, so resuming notifies again if still breaching
        rule.state = 'ok'
    db.session.commit()
    return jsonify(_rule_to_dict(rule)), 200


@app.route('/api/alerts/<int:rule_id>', methods=['DELETE'])
def delete_alert(rule_id):
    if not _admin_ok():
        return _admin_required()
    rule = db.session.get(AlertRule, rule_id)
    if rule is None:
        return jsonify({'error': 'alert not found'}), 404
    AlertEvent.query.filter_by(rule_id=rule_id).delete(synchronize_session=False)
    db.session.delete(rule)
    db.session.commit()
    return '', 204


@app.route('/api/alerts/check', methods=['POST'])
def check_alerts_now():
    """Run one check right away (for testing a rule, or driving checks from cron)."""
    if not _admin_ok():
        return _admin_required()
    return jsonify({'events': evaluate_alerts()}), 200


# ---------------------------------------------------------------------------
# Uptime checks: the tracker requests a URL itself, so an API that is completely
# down (and therefore reports nothing) is still noticed
# ---------------------------------------------------------------------------
# How often the background worker looks for due checks (each check has its own interval)
UPTIME_TICK_SECONDS = 15
UPTIME_USER_AGENT = 'api-behavior-tracker-uptime'
UPTIME_MAX_PARALLEL = 8


class UptimeCheck(db.Model):
    """Request url every interval_seconds; 'down' after failures_before_alert failures in a row."""
    __tablename__ = 'uptime_checks'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    url = db.Column(db.String(1000), nullable=False)
    method = db.Column(db.String(10), nullable=False, default='GET')
    expected_status = db.Column(db.Integer, nullable=True)  # None = any 2xx or 3xx
    interval_seconds = db.Column(db.Integer, nullable=False, default=60)
    timeout_seconds = db.Column(db.Float, nullable=False, default=10)
    failures_before_alert = db.Column(db.Integer, nullable=False, default=2)
    webhook_url = db.Column(db.String(1000), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    state = db.Column(db.String(10), nullable=False, default='unknown')  # unknown | up | down
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    last_status_code = db.Column(db.Integer, nullable=True)
    last_latency_ms = db.Column(db.Float, nullable=True)
    last_error = db.Column(db.String(300), nullable=True)
    last_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_changed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))


class UptimeEvent(db.Model):
    """A check going down or coming back up, and whether its webhook was delivered."""
    __tablename__ = 'uptime_events'

    id = db.Column(db.Integer, primary_key=True)
    check_id = db.Column(db.Integer, db.ForeignKey('uptime_checks.id'), nullable=False, index=True)
    state = db.Column(db.String(10), nullable=False)  # 'down' | 'up'
    status_code = db.Column(db.Integer, nullable=True)
    error = db.Column(db.String(300), nullable=True)
    latency_ms = db.Column(db.Float, nullable=True)
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True,
                           default=lambda: datetime.now(timezone.utc))
    delivered = db.Column(db.Boolean, nullable=True)  # None = check has no webhook
    delivery_error = db.Column(db.String(300), nullable=True)


def _display_url(url):
    """scheme://host[:port]/path: drops credentials and the query, which may hold tokens."""
    parsed = urlparse(url)
    host = parsed.hostname or ''
    if parsed.port:
        host += f':{parsed.port}'
    return f'{parsed.scheme}://{host}{parsed.path}'


def probe_url(url, method='GET', timeout=10, expected_status=None):
    """Request url once. Returns {ok, status_code, latency_ms, error}. Never raises."""
    req = urllib.request.Request(url, method=method, headers={'User-Agent': UPTIME_USER_AGENT})
    status, error = None, None
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code
        e.close()
    except urllib.error.URLError as e:
        error = str(e.reason)[:300] or 'connection failed'
    except Exception as e:  # timeouts, resets...
        error = str(e)[:300] or e.__class__.__name__
    latency = round((time.perf_counter() - start) * 1000, 2)
    ok = False
    if status is not None:
        ok = status == expected_status if expected_status else 200 <= status < 400
        if not ok:
            error = f'HTTP {status}' + (f' (expected {expected_status})' if expected_status else '')
    return {'ok': ok, 'status_code': status, 'latency_ms': latency, 'error': error}


def _duration_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds} s'
    if seconds < 3600:
        return f'{seconds // 60} min'
    hours, minutes = divmod(seconds // 60, 60)
    return f'{hours} h {minutes} min' if minutes else f'{hours} h'


def _uptime_payload(check, event):
    """Webhook body; 'text'/'content' make it a Slack/Discord message."""
    where = f"{check['name']} ({check['display_url']})"
    if event['state'] == 'down':
        reason = event['error'] or f"HTTP {event['status_code']}"
        n = event['consecutive_failures']
        text = f"🔴 DOWN: {where}. {reason} ({n} failed check{'s' if n != 1 else ''} in a row)"
    else:
        text = f"✅ UP: {where} is back"
        if event.get('down_seconds') is not None:
            text += f" after {_duration_text(event['down_seconds'])}"
        text += f". HTTP {event['status_code']} in {event['latency_ms']:g} ms"
    return {
        'text': text,
        'content': text,
        'uptime': {
            'check_id': check['id'],
            'name': check['name'],
            'url': check['display_url'],
            'state': event['state'],
            'status_code': event['status_code'],
            'error': event['error'],
            'latency_ms': event['latency_ms'],
            'consecutive_failures': event['consecutive_failures'],
            'down_seconds': event.get('down_seconds'),
            'at': event['at'],
        },
    }


def _claim_due_checks(now, force):
    """Mark the checks due now as checked and return snapshots of them.

    The claim is an UPDATE ... WHERE last_checked_at is still old, so when several
    processes run the checker, each check is requested by only one of them.
    """
    claimed = []
    for check in UptimeCheck.query.filter_by(is_active=True).order_by(UptimeCheck.id).all():
        # Slack so a check is not skipped for being a fraction of a second early
        cutoff = now if force else now - timedelta(
            seconds=check.interval_seconds - min(5.0, check.interval_seconds * 0.1))
        last = check.last_checked_at
        if last is not None and _aware_utc(last) > cutoff:
            continue
        query = UptimeCheck.query.filter(UptimeCheck.id == check.id)
        query = query.filter(UptimeCheck.last_checked_at.is_(None)) if last is None else \
            query.filter(UptimeCheck.last_checked_at <= cutoff)
        if query.update({'last_checked_at': now}, synchronize_session=False) == 1:
            claimed.append({
                'id': check.id, 'name': check.name, 'url': check.url,
                'display_url': _display_url(check.url), 'method': check.method,
                'expected_status': check.expected_status,
                'timeout_seconds': check.timeout_seconds,
                'failures_before_alert': check.failures_before_alert,
                'webhook_url': check.webhook_url,
            })
    db.session.commit()
    return claimed


def _record_probe(check, result, now):
    """Store one probe result; returns an event dict when the check changed between up and down."""
    row = db.session.get(UptimeCheck, check['id'])
    if row is None or not row.is_active:
        db.session.rollback()
        return None  # deleted or paused while the request was in flight
    prev = row.state
    failures = 0 if result['ok'] else row.consecutive_failures + 1
    if result['ok']:
        new = 'up'
    elif failures >= row.failures_before_alert:
        new = 'down'
    else:
        new = prev  # not enough failures in a row yet
    down_since = _aware_utc(row.last_changed_at) if prev == 'down' and row.last_changed_at else None
    UptimeCheck.query.filter_by(id=row.id).update({
        'consecutive_failures': failures,
        'last_status_code': result['status_code'],
        'last_latency_ms': result['latency_ms'],
        'last_error': result['error'],
    }, synchronize_session=False)
    event = None
    if new != prev and UptimeCheck.query.filter_by(id=row.id, state=prev).update(
            {'state': new, 'last_changed_at': now}, synchronize_session=False) == 1:
        # unknown -> up is the first successful check, not a recovery: no event
        if new == 'down' or prev == 'down':
            event = UptimeEvent(check_id=row.id, state=new, status_code=result['status_code'],
                                error=result['error'], latency_ms=result['latency_ms'],
                                consecutive_failures=failures, created_at=now)
            db.session.add(event)
    db.session.commit()
    if event is None:
        return None
    return {
        'id': event.id, 'check_id': row.id, 'name': check['name'], 'state': event.state,
        'status_code': event.status_code, 'error': event.error, 'latency_ms': event.latency_ms,
        'consecutive_failures': failures, 'at': now.isoformat(),
        'down_seconds': (now - down_since).total_seconds() if down_since else None,
    }


def run_uptime_checks(now=None, force=False):
    """Request every due check (all active ones with force=True).

    Returns (results, events): one result per check requested, and the down/up events created.
    """
    now = now or datetime.now(timezone.utc)
    with app.app_context():
        due = _claim_due_checks(now, force)
    if not due:
        return [], []
    with ThreadPoolExecutor(max_workers=min(UPTIME_MAX_PARALLEL, len(due))) as pool:
        probes = list(pool.map(lambda c: probe_url(c['url'], c['method'], c['timeout_seconds'],
                                                   c['expected_status']), due))
    results, events = [], []
    with app.app_context():
        for check, result in zip(due, probes):
            results.append(dict(result, check_id=check['id'], name=check['name']))
            try:
                event = _record_probe(check, result, now)
            except Exception:
                logger.exception("Saving uptime result failed for check %s", check['id'])
                db.session.rollback()
                continue
            if event is None:
                continue
            if check['webhook_url']:
                delivered, error = _post_webhook(check['webhook_url'], _uptime_payload(check, event))
                UptimeEvent.query.filter_by(id=event['id']).update(
                    {'delivered': delivered, 'delivery_error': error}, synchronize_session=False)
                db.session.commit()
                event.update(delivered=delivered, delivery_error=error)
                if not delivered:
                    logger.warning("Uptime webhook for check %s failed: %s", check['id'], error)
            events.append(event)
    return results, events


def _check_to_dict(check):
    return {
        'id': check.id,
        'name': check.name,
        # Only scheme, host and path: a query string or user:password may hold secrets
        'url': _display_url(check.url),
        'method': check.method,
        'expected_status': check.expected_status,
        'interval_seconds': check.interval_seconds,
        'timeout_seconds': check.timeout_seconds,
        'failures_before_alert': check.failures_before_alert,
        'is_active': check.is_active,
        'state': check.state if check.is_active else 'paused',
        'consecutive_failures': check.consecutive_failures,
        'last_status_code': check.last_status_code,
        'last_latency_ms': check.last_latency_ms,
        'last_error': check.last_error,
        'last_checked_at': _aware_utc(check.last_checked_at).isoformat() if check.last_checked_at else None,
        'last_changed_at': _aware_utc(check.last_changed_at).isoformat() if check.last_changed_at else None,
        'webhook_host': _webhook_host(check.webhook_url),
        'created_at': _aware_utc(check.created_at).isoformat(),
    }


def _http_url_ok(url):
    parsed = urlparse(url) if isinstance(url, str) else None
    return (parsed is not None and parsed.scheme in ('http', 'https')
            and bool(parsed.hostname) and len(url) <= 1000)


def _parse_check(data, existing=None):
    """Validate a create (existing=None) or partial update. Returns (fields, None) or (None, (msg, status))."""
    if not isinstance(data, dict):
        return None, ('body must be a JSON object', 400)
    allowed = {'name', 'url', 'method', 'expected_status', 'interval_seconds', 'timeout_seconds',
               'failures_before_alert', 'webhook_url', 'is_active'}
    unknown = sorted(set(data) - allowed)
    if unknown:
        return None, (f"unknown field(s): {', '.join(unknown)}", 400)
    if existing is None:
        missing = [f for f in ('name', 'url') if f not in data]
        if missing:
            return None, (f"missing field(s): {', '.join(missing)}", 400)
    out = {}
    if 'name' in data:
        name = data['name']
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            return None, ("'name' must be a non-empty string up to 100 chars", 400)
        out['name'] = name.strip()
    if 'url' in data:
        if not _http_url_ok(data['url']):
            return None, ("'url' must be an http(s) URL up to 1000 chars", 400)
        out['url'] = data['url']
    if 'method' in data:
        method = data['method']
        if not isinstance(method, str) or method.upper() not in ('GET', 'HEAD'):
            return None, ("'method' must be GET or HEAD", 400)
        out['method'] = method.upper()
    if 'expected_status' in data:
        status = data['expected_status']
        if status is not None and (not _is_int(status) or not 100 <= status <= 599):
            return None, ("'expected_status' must be an HTTP status 100-599, or null for any 2xx/3xx", 400)
        out['expected_status'] = status
    if 'interval_seconds' in data:
        if not _is_int(data['interval_seconds']) or not 30 <= data['interval_seconds'] <= 3600:
            return None, ("'interval_seconds' must be an integer 30-3600", 400)
        out['interval_seconds'] = data['interval_seconds']
    if 'timeout_seconds' in data:
        if not _is_number(data['timeout_seconds']) or not 1 <= data['timeout_seconds'] <= 30:
            return None, ("'timeout_seconds' must be a number 1-30", 400)
        out['timeout_seconds'] = float(data['timeout_seconds'])
    if 'failures_before_alert' in data:
        if not _is_int(data['failures_before_alert']) or not 1 <= data['failures_before_alert'] <= 10:
            return None, ("'failures_before_alert' must be an integer 1-10", 400)
        out['failures_before_alert'] = data['failures_before_alert']
    if 'webhook_url' in data:
        url = data['webhook_url']
        if url in (None, ''):
            out['webhook_url'] = None
        elif not _http_url_ok(url):
            return None, ("'webhook_url' must be an http(s) URL up to 1000 chars", 400)
        else:
            out['webhook_url'] = url
    if 'is_active' in data:
        if not isinstance(data['is_active'], bool):
            return None, ("'is_active' must be true or false", 400)
        out['is_active'] = data['is_active']
    return out, None


@app.route('/api/uptime', methods=['GET'])
@require_api_key
def list_uptime_checks():
    """Uptime checks and their current state."""
    checks = [_check_to_dict(c) for c in UptimeCheck.query.order_by(UptimeCheck.id).all()]
    return jsonify({
        'down_count': sum(1 for c in checks if c['state'] == 'down'),
        'background_checks': ALERT_CHECK_SECONDS > 0,
        'checks': checks,
    }), 200


@app.route('/api/uptime/events', methods=['GET'])
@require_api_key
def list_uptime_events():
    """Most recent down/up events, newest first."""
    limit = max(1, min(request.args.get('limit', 20, type=int), 200))
    rows = db.session.query(UptimeEvent, UptimeCheck.name).join(
        UptimeCheck, UptimeCheck.id == UptimeEvent.check_id
    ).order_by(desc(UptimeEvent.created_at), desc(UptimeEvent.id)).limit(limit).all()
    return jsonify({'events': [
        {
            'id': e.id,
            'check_id': e.check_id,
            'check_name': name,
            'state': e.state,
            'status_code': e.status_code,
            'error': e.error,
            'latency_ms': e.latency_ms,
            'consecutive_failures': e.consecutive_failures,
            'created_at': _aware_utc(e.created_at).isoformat(),
            'delivered': e.delivered,
            'delivery_error': e.delivery_error,
        }
        for e, name in rows
    ]}), 200


@app.route('/api/uptime', methods=['POST'])
def create_uptime_check():
    if not _admin_ok():
        return _admin_required()
    fields, err = _parse_check(request.get_json(silent=True))
    if err:
        return jsonify({'error': err[0]}), err[1]
    check = UptimeCheck(**fields)
    db.session.add(check)
    db.session.commit()
    return jsonify(_check_to_dict(check)), 201


@app.route('/api/uptime/<int:check_id>', methods=['PATCH'])
def update_uptime_check(check_id):
    if not _admin_ok():
        return _admin_required()
    check = db.session.get(UptimeCheck, check_id)
    if check is None:
        return jsonify({'error': 'uptime check not found'}), 404
    fields, err = _parse_check(request.get_json(silent=True), existing=check)
    if err:
        return jsonify({'error': err[0]}), err[1]
    for key, value in fields.items():
        setattr(check, key, value)
    # Pausing, or pointing the check somewhere else, starts it over: the old
    # state says nothing about the new target
    if fields.get('is_active') is False or any(
            k in fields for k in ('url', 'method', 'expected_status')):
        check.state = 'unknown'
        check.consecutive_failures = 0
        check.last_checked_at = None
    db.session.commit()
    return jsonify(_check_to_dict(check)), 200


@app.route('/api/uptime/<int:check_id>', methods=['DELETE'])
def delete_uptime_check(check_id):
    if not _admin_ok():
        return _admin_required()
    check = db.session.get(UptimeCheck, check_id)
    if check is None:
        return jsonify({'error': 'uptime check not found'}), 404
    UptimeEvent.query.filter_by(check_id=check_id).delete(synchronize_session=False)
    db.session.delete(check)
    db.session.commit()
    return '', 204


@app.route('/api/uptime/check', methods=['POST'])
def run_uptime_checks_now():
    """Request every active check right away (for testing, or driving checks from cron)."""
    if not _admin_ok():
        return _admin_required()
    results, events = run_uptime_checks(force=True)
    return jsonify({'results': results, 'events': events}), 200


if __name__ == '__main__':
    # Run the app
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG') == '1'
    app.run(host='0.0.0.0', port=port, debug=debug)
