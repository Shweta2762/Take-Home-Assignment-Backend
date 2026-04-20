# NGO Reporting Backend (Flask)

Backend API for monthly NGO report submission, async CSV bulk uploads, job status tracking, and monthly dashboard aggregation.

## Tech stack

- Python + Flask
- SQLite (persistent file database)
- Flask-SQLAlchemy ORM
- Background CSV processing via `ThreadPoolExecutor`

## Setup

1. Create and activate a virtual environment.
2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Run the API:

```bash
python app.py
```

The server starts on `http://localhost:5000` by default.

## Environment variables (optional)

- `PORT`: API port (default `5000`)
- `DATABASE_URL`: SQLAlchemy DB URL (default points to local SQLite file `ngo_reports.db`)
- `JWT_SECRET`: secret key used to sign auth tokens

## Authentication

- `POST /api/auth/login` with one of:
  - `User / Password` (role: `user`)
  - `Admin / admin123` (role: `admin`)
- Include bearer token in request header:
  - `Authorization: Bearer <accessToken>`
- Dashboard summary endpoint requires admin role.

## API endpoints

### 1) Submit single report

- `POST /api/report`
- Body:

```json
{
  "ngoId": "NGO-1001",
  "month": "2026-04",
  "peopleHelped": 120,
  "eventsConducted": 4,
  "fundsUtilized": 55000.5
}
```

Notes:
- Idempotent for `ngoId + month` (same pair updates existing row instead of duplicate insert).

### 2) Upload CSV (async)

- `POST /reports/upload`
- Content-Type: `multipart/form-data`
- Form field: `file` (CSV)
- Response:

```json
{
  "jobId": "uuid-value"
}
```

Accepted CSV header variants include:
- `ngoId`, `ngo_id`, `ngo id`
- `peopleHelped`, `people_helped`, `people helped`
- `eventsConducted`, `events_conducted`, `events conducted`
- `fundsUtilized`, `funds_utilized`, `funds utilized`

### 3) Check job status

- `GET /api/reports/jobs/{jobId}`
- Response:

```json
{
  "jobId": "uuid-value",
  "status": "processing",
  "totalRows": 50,
  "processedRows": 35,
  "successfulRows": 30,
  "failedRows": 5,
  "failedDetails": ["Row 3: month must be in YYYY-MM format."]
}
```

### 4) Dashboard summary by month

- `GET /dashboard?month=YYYY-MM`
- Response:

```json
{
  "totalNgosReporting": 16,
  "totalPeopleHelped": 8120,
  "totalEventsConducted": 234,
  "totalFundsUtilized": 1289090.25
}
```

## Error handling and behavior

- Input validation for required fields and numeric non-negative values.
- CSV rows are processed independently to allow partial failures.
- Job continues even when some rows fail; failure details are preserved.

## Swagger docs

- Start the backend and open `http://localhost:5000/apidocs/`.
- Swagger UI documents all available endpoints with request and response shapes.

## Quick smoke test

1. `GET /api/health` should return `{ "status": "ok" }`.
2. Submit one report with `POST /api/report`.
3. Upload a CSV using `POST /reports/upload`.
4. Poll `GET /api/reports/jobs/{jobId}` until status is `completed`.
5. Read monthly metrics from `GET /dashboard?month=2026-04`.
