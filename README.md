# API Behavior Tracker

A production-inspired monitoring system that tracks and analyzes backend API usage. Built with Flask, PostgreSQL, Docker, and Kubernetes, designed to run on AWS (EKS or EC2).

## Features

- **Automatic Request Logging**: Every API request is automatically logged with endpoint, method, status code, latency, and timestamp
- **PostgreSQL Storage**: All request data is stored in a relational database with proper indexing
- **Analytics Endpoints**: REST APIs to query metrics like:
  - Most frequently used endpoints
  - Error rates by endpoint
  - Average response times
  - Overall summary statistics
- **CloudWatch Integration**: Optional AWS CloudWatch logging for centralized log management
- **Kubernetes Ready**: Complete K8s manifests for deployment
- **Docker Containerized**: Production-ready Docker configuration

### Recent updates
- **Python 3.12+**: Replaced deprecated `datetime.utcnow()` with `datetime.now(timezone.utc)`; timestamps stored as timezone-aware.
- **K8s startup**: Lazy DB init on first request so the app can start before PostgreSQL is ready.
- **API safety**: Analytics `limit` and `hours` query params are capped (e.g. limit ≤ 1000, hours ≤ 720).
- **CloudWatch**: Sequence-token handling for `put_log_events` when using existing log streams.
- **Dependencies**: Pinned with minimum versions (e.g. `Flask>=3.0.0,<4`) for security updates.

## Authentication

Protected routes (`/api/analytics/*` and `/api/requests`) require the header `X-API-Key`. Set `ANALYTICS_API_KEY` in your environment (or copy `env.example` to `.env` for Docker Compose). If it is unset, those endpoints return **503**. This is a **single shared key** for now.

```bash
curl -H "X-API-Key: your-secret-key" http://localhost:5000/api/analytics/summary
```

`/health` and `/dashboard` do not require a key. The dashboard stores the key in `sessionStorage` and sends it on each fetch.

## Logging design

Request logging is **asynchronous**. `after_request` builds a record (endpoint, method, status, latency, timestamp, IP, user-agent) and `put_nowait`s it on an in-memory `queue.Queue` (max size `LOG_QUEUE_MAX`, default 10000). If the queue is full, the record is **dropped** and a counter is incremented — the HTTP response is never delayed or failed by logging.

A **daemon worker thread** (started lazily on the first logged request, one per Gunicorn process) batch-inserts into PostgreSQL when it has `LOG_BATCH_SIZE` records (default 100) **or** `LOG_FLUSH_SECONDS` (default 2) have passed. CloudWatch, if configured, is written from this worker, not from the request. `flush_logs()` drains the queue immediately (used in tests and on shutdown). Queued records are also flushed at process exit; `SIGTERM` is passed on to the server's own handler so shutdown proceeds normally.

**Trade-off:** if the process crashes hard (OOM, `kill -9`), up to a few seconds of logs still in the queue can be lost. That is accepted for now in exchange for not blocking every request on a database write.

If a batch insert fails (for example, the database is briefly unreachable), the batch is kept and retried on later flushes. After `LOG_WRITE_ATTEMPTS` failures (default 3), it is counted in `dropped_count`, so lost records are never silent.

`GET /api/analytics/logger-status` reports `queue_size` (including batches waiting for a retry), `dropped_count`, and `total_written_count`.

Requests that browsers and crawlers make on their own (`/favicon.ico`, `/robots.txt`, `/sitemap.xml`, `/apple-touch-icon*`, `/.well-known/*`) are not logged. Otherwise every page view would add a 404 to the error rate. Latency is measured from after the one-time table setup, so the first request is not inflated.

### What counts as an error

`error_count` and `error_rate_percent` include every status of 400 or higher. Summary, error-rates and timeseries also split that number:

| Field | Meaning |
|---|---|
| `client_error_count` | 4xx: the caller sent a bad request (bad key, unknown route, invalid input) |
| `server_error_count` / `server_error_rate_percent` | 5xx: your API failed. Watch this one for outages. |
| `server_errors` (timeseries buckets) | 5xx count in that bucket |

Timeseries buckets are computed in UTC on epoch seconds, so they are correct whatever timezone the Postgres session uses.

## Tracking other apps (ingestion)

The tracker can record traffic from *other* APIs. Each app is a **project** with its own API key.

1. Set `ADMIN_TOKEN` on the tracker (the project endpoint is disabled while it is empty).
2. Create a project (the key is shown once; only its SHA-256 hash is stored):
```bash
curl -X POST http://localhost:5000/api/projects \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "my-shop-api"}'
```
3. Send events with `X-API-Key` (max `INGEST_MAX_EVENTS`=500 per call; `202` = accepted, `503` + `Retry-After` = busy):
```bash
curl -X POST http://localhost:5000/api/ingest \
  -H "X-API-Key: apt_..." -H "Content-Type: application/json" \
  -d '{"events": [{"endpoint": "/orders/<id>", "method": "GET", "status_code": 200, "latency_ms": 12.5}]}'
```
Optional per event: `timestamp` (ISO 8601, not >5 min in the future), `ip_address`, `user_agent`. Invalid events are rejected individually and listed in the response; valid ones in the same batch are still stored.

For Flask apps, `clients/flask_middleware.py` does this automatically (`track_api(app, url, key)`).

**Existing database?** Run `migrations/001_projects_and_ingest.sql` once (adds `projects` and `api_requests.project_id`).

### Per-project analytics

Every analytics endpoint and `GET /api/requests` accept an optional `project` query parameter:

| `project=` | Rows included |
|---|---|
| *(omitted)* or `all` | All traffic |
| `self` | The tracker's own traffic |
| `<id>` | That project's events (`404` if no such project, `400` if not an id) |

```bash
curl "http://localhost:5000/api/analytics/summary?hours=24&project=1" -H "X-API-Key: $ANALYTICS_API_KEY"
```

`GET /api/projects` (with the analytics key) lists projects as `id`, `name`, `key_prefix`, `is_active` and `created_at`; keys and hashes are never returned. The dashboard's **Project** picker uses it.

## Alerts

An alert rule watches one metric over a recent window and notifies you when it goes **above** a threshold. A rule notifies once when it starts firing and once when it recovers. It does not repeat every minute while the problem lasts.

| Metric | Unit | Meaning |
|---|---|---|
| `server_error_rate` | % | 5xx responses (your API failing) |
| `error_rate` | % | All responses of 400 or higher |
| `p95_latency` | ms | 95th-percentile response time |
| `avg_latency` | ms | Average response time |

Create a rule (admin token). This one posts to a Slack incoming webhook when more than 5% of checkout requests fail over 5 minutes:

```bash
curl -X POST http://localhost:5000/api/alerts \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Checkout is failing", "project": "1", "metric": "server_error_rate",
       "threshold": 5, "window_minutes": 5, "min_requests": 20,
       "webhook_url": "https://hooks.slack.com/services/..."}'
```

| Field | Required | Notes |
|---|---|---|
| `name` | yes | Up to 100 chars |
| `metric` | yes | One of the metrics above |
| `threshold` | yes | Fires when the value is **greater** than this; 0-100 for rates |
| `project` | no | `all` (default), `self` or a project id, the same as `?project=` |
| `window_minutes` | no | 1-1440, default 5 |
| `min_requests` | no | Default 20. With fewer requests in the window, the rule waits and keeps its state, so 1 failure out of 2 requests does not fire. |
| `webhook_url` | no | `http(s)` URL. Without one, the event is still recorded and shown on the dashboard. |
| `is_active` | no | `false` pauses the rule. Pausing resets it, so resuming notifies again if it is still breaching. |

**Webhook body.** A JSON `POST` whose `text` (Slack) and `content` (Discord) fields hold a readable message, plus an `alert` object with the details:

```json
{"text": "🔴 FIRING: Checkout is failing (checkout-api). 5xx rate 25% > 5% over the last 5 min (40 requests)",
 "alert": {"rule_id": 1, "name": "Checkout is failing", "state": "firing", "metric": "server_error_rate",
           "value": 25.0, "threshold": 5.0, "unit": "%", "window_minutes": 5, "project": "1",
           "project_name": "checkout-api", "request_count": 40, "at": "2026-12-04T10:41:12+00:00"}}
```

Delivery is attempted once, with a timeout of `ALERT_WEBHOOK_TIMEOUT`. The result (`delivered`, `delivery_error`) is stored on the event and shown on the dashboard.

| Endpoint | Auth | |
|---|---|---|
| `GET /api/alerts` | analytics key | Rules with current state (`ok`, `firing`, `paused`), last value and `firing_count`. Only the webhook host is returned, never the URL. |
| `GET /api/alerts/events?limit=20` | analytics key | Recent firing/resolved events, newest first |
| `POST /api/alerts` | admin | Create a rule |
| `PATCH /api/alerts/<id>` | admin | Change any field |
| `DELETE /api/alerts/<id>` | admin | Delete a rule and its events |
| `POST /api/alerts/check` | admin | Check every rule now, for testing a rule or running checks from cron |

**How checks run.** Each app process runs a background checker every `ALERT_CHECK_SECONDS` (default 60). With several Gunicorn workers, each one checks. A state change is recorded with `UPDATE ... WHERE state = <old state>`, so only one process wins it and sends the webhook. To run checks only from cron, set `ALERT_CHECK_SECONDS=0` and call `POST /api/alerts/check`.

The dashboard's **Alerts** card lists every rule and the recent activity. When anything is firing, a badge appears under the greeting.

## Architecture

```
┌─────────────┐
│   Client    │
└──────┬──────┘
       │
       ▼
┌─────────────────────────────────┐
│   Kubernetes Service            │
│   (LoadBalancer/NodePort)       │
└──────┬──────────────────────────┘
       │
       ▼
┌─────────────────────────────────┐
│   API Tracker Pods (2 replicas)│
│   - Flask Application           │
│   - Request Middleware           │
│   - CloudWatch Logger           │
└──────┬──────────────────────────┘
       │
       ├─────────────────┐
       ▼                 ▼
┌─────────────┐   ┌──────────────┐
│ PostgreSQL  │   │  CloudWatch  │
│  Database   │   │     Logs     │
└─────────────┘   └──────────────┘
```

## Quick Start

### Deploy to Render

`render.yaml` sets up the app (from the Dockerfile) and a PostgreSQL database.

1. In [Render](https://dashboard.render.com): **New → Blueprint**, connect this GitHub repo and click **Apply**.
2. When the deploy is live, open the web service's **Environment** tab and copy the generated `ANALYTICS_API_KEY` (for the dashboard) and `ADMIN_TOKEN` (for creating projects and alerts).
3. Open `https://<your-service>.onrender.com/dashboard` and enter the analytics key.

Tables are created automatically on the first request. Every push to `main` redeploys.

Both plans in `render.yaml` are **free**. A free web service sleeps after about 15 minutes without traffic, which pauses the alert checks and makes the first request after a sleep slow. A free database is deleted after 30 days. For real monitoring, change the plans to paid ones in `render.yaml` or in the Render dashboard.

### Local Development with Docker Compose

1. **Clone and navigate to the project**:
```bash
cd "API behaviour tracker"
```

2. **Set up environment variables** (`ANALYTICS_API_KEY` is needed for analytics; AWS values are optional, for CloudWatch):
```bash
export ANALYTICS_API_KEY=your-secret-key
export AWS_ACCESS_KEY_ID=your_access_key
export AWS_SECRET_ACCESS_KEY=your_secret_key
export AWS_REGION=us-east-1
```

3. **Start the services**:
```bash
docker-compose up -d
```

4. **Verify the application is running**:
```bash
curl http://localhost:5000/health
```

5. **Make some test requests**:
```bash
curl -H "X-API-Key: your-secret-key" http://localhost:5000/api/analytics/summary
curl -H "X-API-Key: your-secret-key" http://localhost:5000/api/analytics/most-used
```

### Kubernetes Deployment

#### Prerequisites
- Kubernetes cluster (EKS or EC2 with kubeadm)
- `kubectl` configured
- Docker image built and pushed to a registry

#### Step 1: Build and Push Docker Image

```bash
# Build the image
docker build -t api-tracker:latest .

# Tag for your registry (example for ECR)
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin <account-id>.dkr.ecr.us-east-1.amazonaws.com
docker tag api-tracker:latest <account-id>.dkr.ecr.us-east-1.amazonaws.com/api-tracker:latest
docker push <account-id>.dkr.ecr.us-east-1.amazonaws.com/api-tracker:latest
```

#### Step 2: Update Kubernetes Manifests

1. **Update `k8s/deployment.yaml`** with your container image URL:
```yaml
image: <your-registry>/api-tracker:latest
```

2. **Update `k8s/secret.yaml`** with your AWS credentials:
```bash
# Encode your secrets
echo -n 'your-aws-access-key' | base64
echo -n 'your-aws-secret-key' | base64
```

#### Step 3: Deploy to Kubernetes

```bash
# Create namespace
kubectl apply -f k8s/namespace.yaml

# Create secrets (update with your values first!)
kubectl apply -f k8s/secret.yaml

# Create configmap
kubectl apply -f k8s/configmap.yaml

# Deploy PostgreSQL
kubectl apply -f k8s/postgres-deployment.yaml

# Wait for PostgreSQL to be ready
kubectl wait --for=condition=ready pod -l app=postgres -n api-tracker --timeout=300s

# Deploy API Tracker
kubectl apply -f k8s/deployment.yaml

# Check status
kubectl get pods -n api-tracker
kubectl get services -n api-tracker
```

#### Step 4: Access the Service

**For EKS (LoadBalancer)**:
```bash
kubectl get svc api-tracker-service -n api-tracker
# Use the EXTERNAL-IP from the output
```

**For EC2 (NodePort)**:
```bash
# Change service type to NodePort in k8s/deployment.yaml
kubectl get svc api-tracker-service -n api-tracker
# Access via <node-ip>:<nodeport>
```

## API Endpoints

### Health Check
```
GET /health
```
Returns application health status.

### Analytics Endpoints

#### Summary Statistics
```
GET /api/analytics/summary?hours=24
```
Returns overall statistics:
- Total requests
- Error count and rate
- Average latency
- Unique endpoints

#### Most Used Endpoints
```
GET /api/analytics/most-used?limit=10&hours=24
```
Returns the most frequently accessed endpoints.

#### Error Rates
```
GET /api/analytics/error-rates?hours=24
```
Returns error rates by endpoint (status codes >= 400).

#### Average Response Times
```
GET /api/analytics/response-times?hours=24
```
Returns average, min, and max latency by endpoint.

#### Recent Requests
```
GET /api/requests?limit=100&hours=1
```
Returns recent API requests with full details.

## Database Schema

```sql
CREATE TABLE api_requests (
    id SERIAL PRIMARY KEY,
    endpoint VARCHAR(500) NOT NULL,
    method VARCHAR(10) NOT NULL,
    status_code INTEGER NOT NULL,
    latency_ms FLOAT NOT NULL,
    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ip_address VARCHAR(45),
    user_agent VARCHAR(500)
);

-- Indexes for performance
CREATE INDEX idx_endpoint ON api_requests(endpoint);
CREATE INDEX idx_method ON api_requests(method);
CREATE INDEX idx_status_code ON api_requests(status_code);
CREATE INDEX idx_timestamp ON api_requests(timestamp);
```

## Configuration

### Environment Variables

- `DATABASE_URL`: PostgreSQL connection string (default: `postgresql://api_tracker:password@localhost:5432/api_tracker`)
- `PORT`: Application port (default: `5000`)
- `AWS_REGION`: AWS region for CloudWatch (default: `us-east-1`)
- `AWS_ACCESS_KEY_ID`: AWS access key for CloudWatch
- `AWS_SECRET_ACCESS_KEY`: AWS secret key for CloudWatch
- `CLOUDWATCH_LOG_GROUP`: CloudWatch log group name (default: `api-behavior-tracker`)
- `CLOUDWATCH_LOG_STREAM`: CloudWatch log stream name (default: `api-requests`)
- `ALERT_CHECK_SECONDS`: Seconds between alert checks (default: `60`; `0` turns the background checker off)
- `ALERT_WEBHOOK_TIMEOUT`: Seconds to wait for an alert webhook (default: `5`)
- `LOG_WRITE_ATTEMPTS`: Insert attempts for a log batch before it is counted as dropped (default: `3`)

### Kubernetes ConfigMap

Configuration is managed via `k8s/configmap.yaml`. Update it to change non-sensitive settings.

### Kubernetes Secrets

Sensitive data (AWS credentials, database passwords) are stored in `k8s/secret.yaml`. **Never commit real secrets to version control!**

## Monitoring and Scaling

### View Logs
```bash
# Application logs
kubectl logs -f deployment/api-tracker -n api-tracker

# PostgreSQL logs
kubectl logs -f deployment/postgres -n api-tracker
```

### Scale the Application
```bash
kubectl scale deployment api-tracker --replicas=5 -n api-tracker
```

### Check Metrics
```bash
# Pod status
kubectl get pods -n api-tracker

# Service endpoints
kubectl get endpoints api-tracker-service -n api-tracker

# Resource usage
kubectl top pods -n api-tracker
```

## Production Considerations

1. **Database**: Use managed PostgreSQL (RDS) instead of in-cluster database
2. **Secrets**: Use AWS Secrets Manager or External Secrets Operator
3. **Monitoring**: Integrate with Prometheus and Grafana
4. **Backup**: Set up database backups
5. **Security**: Use TLS/HTTPS, network policies, and RBAC
6. **High Availability**: Use multiple database replicas and proper health checks
7. **Resource Limits**: Adjust CPU/memory limits based on load

## SQL Query Examples

The application uses several meaningful SQL queries:

### Most Used Endpoints
```sql
SELECT endpoint, method, COUNT(*) as count
FROM api_requests
WHERE timestamp >= NOW() - INTERVAL '24 hours'
GROUP BY endpoint, method
ORDER BY count DESC
LIMIT 10;
```

### Error Rates
```sql
SELECT 
    endpoint,
    method,
    COUNT(*) as total,
    SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) as errors,
    ROUND(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) * 100.0 / COUNT(*), 2) as error_rate
FROM api_requests
WHERE timestamp >= NOW() - INTERVAL '24 hours'
GROUP BY endpoint, method
ORDER BY error_rate DESC;
```

### Average Response Times
```sql
SELECT 
    endpoint,
    method,
    AVG(latency_ms) as avg_latency,
    MIN(latency_ms) as min_latency,
    MAX(latency_ms) as max_latency,
    COUNT(*) as request_count
FROM api_requests
WHERE timestamp >= NOW() - INTERVAL '24 hours'
GROUP BY endpoint, method
ORDER BY avg_latency DESC;
```

## Troubleshooting

### Database Connection Issues
```bash
# Check PostgreSQL pod
kubectl get pods -n api-tracker
kubectl logs postgres-xxx -n api-tracker

# Test connection
kubectl exec -it postgres-xxx -n api-tracker -- psql -U api_tracker -d api_tracker
```

### Application Not Starting
```bash
# Check pod logs
kubectl logs -f deployment/api-tracker -n api-tracker

# Check pod events
kubectl describe pod <pod-name> -n api-tracker
```

### CloudWatch Not Logging
- Verify AWS credentials are set correctly
- Check IAM permissions for CloudWatch Logs
- Verify log group exists in CloudWatch console

## License

MIT License - feel free to use this project for learning and production purposes.
