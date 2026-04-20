import csv
import io
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Dict, List

from flask import Flask, jsonify, request, Response
from flask_cors import CORS
from flasgger import Swagger, swag_from
import jwt
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import UniqueConstraint, func


MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
JWT_ALGORITHM = "HS256"
TOKEN_EXPIRY_HOURS = 12
USERS = {
    "User": {"password": "Password", "role": "user"},
    "Admin": {"password": "admin123", "role": "admin"},
}

db = SQLAlchemy()
executor = ThreadPoolExecutor(max_workers=4)


class Report(db.Model):
    __tablename__ = "reports"

    id = db.Column(db.Integer, primary_key=True)
    ngo_id = db.Column(db.String(120), nullable=False)
    month = db.Column(db.String(7), nullable=False)
    people_helped = db.Column(db.Integer, nullable=False)
    events_conducted = db.Column(db.Integer, nullable=False)
    funds_utilized = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    __table_args__ = (
        UniqueConstraint("ngo_id", "month", name="uq_reports_ngo_month"),
    )


class UploadJob(db.Model):
    __tablename__ = "upload_jobs"

    job_id = db.Column(db.String(36), primary_key=True)
    status = db.Column(db.String(20), nullable=False, default="queued")
    total_rows = db.Column(db.Integer, nullable=False, default=0)
    processed_rows = db.Column(db.Integer, nullable=False, default=0)
    successful_rows = db.Column(db.Integer, nullable=False, default=0)
    failed_rows = db.Column(db.Integer, nullable=False, default=0)
    failed_details = db.Column(db.Text, nullable=False, default="[]")
    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )


def create_app() -> Flask:
    app = Flask(__name__)
    db_path = os.path.join(os.path.dirname(__file__), "ngo_reports.db")
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
        "DATABASE_URL", f"sqlite:///{db_path}"
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SWAGGER"] = {
        "title": "NGO Reporting API",
        "uiversion": 3,
        "specs_route": "/apidocs/",
    }

    CORS(app)
    db.init_app(app)
    Swagger(
        app,
        template={
            "swagger": "2.0",
            "info": {
                "title": "NGO Reporting API",
                "description": "APIs for NGO monthly reports, bulk CSV jobs, and dashboard metrics.",
                "version": "1.0.0",
            },
            "basePath": "/",
            "schemes": ["http", "https"],
        },
    )

    with app.app_context():
        db.create_all()

    register_routes(app)
    return app


def parse_failed_details(raw: str) -> List[str]:
    try:
        parsed = json.loads(raw or "[]")
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def get_jwt_secret() -> str:
    return os.environ.get("JWT_SECRET", "take-ngo-dev-secret")


def create_access_token(username: str, role: str) -> str:
    payload = {
        "sub": username,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=TOKEN_EXPIRY_HOURS),
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> Dict[str, Any]:
    return jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])


def auth_error(message: str, status_code: int = 401) -> Any:
    return jsonify({"error": message}), status_code


def require_auth(allowed_roles: List[str] | None = None):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return auth_error("Missing or invalid Authorization header.")

            token = auth_header.split(" ", 1)[1].strip()
            try:
                claims = decode_access_token(token)
            except jwt.ExpiredSignatureError:
                return auth_error("Token has expired.")
            except jwt.InvalidTokenError:
                return auth_error("Invalid token.")

            request.user = {"username": claims.get("sub"), "role": claims.get("role")}
            if allowed_roles and request.user["role"] not in allowed_roles:
                return auth_error("You do not have permission to access this resource.", 403)

            return func(*args, **kwargs)

        return wrapper

    return decorator


def serialize_job(job: UploadJob) -> Dict[str, Any]:
    return {
        "jobId": job.job_id,
        "status": job.status,
        "totalRows": job.total_rows,
        "processedRows": job.processed_rows,
        "successfulRows": job.successful_rows,
        "failedRows": job.failed_rows,
        "failedDetails": parse_failed_details(job.failed_details),
    }


def normalize_row_keys(row: Dict[str, Any]) -> Dict[str, Any]:
    return {str(key).strip().lower(): value for key, value in row.items()}


def validate_month(month: str) -> bool:
    return bool(MONTH_PATTERN.match(month))


def clean_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not payload:
        raise ValueError("Request body is required.")

    ngo_id = str(payload.get("ngoId", "")).strip()
    month = str(payload.get("month", "")).strip()

    if not ngo_id:
        raise ValueError("ngoId is required.")
    if not validate_month(month):
        raise ValueError("month must be in YYYY-MM format.")

    try:
        people_helped = int(payload.get("peopleHelped"))
        events_conducted = int(payload.get("eventsConducted"))
        funds_utilized = float(payload.get("fundsUtilized"))
    except (TypeError, ValueError):
        raise ValueError(
            "peopleHelped, eventsConducted, and fundsUtilized must be valid numbers."
        )

    if people_helped < 0 or events_conducted < 0 or funds_utilized < 0:
        raise ValueError(
            "peopleHelped, eventsConducted, and fundsUtilized must be non-negative."
        )

    return {
        "ngo_id": ngo_id,
        "month": month,
        "people_helped": people_helped,
        "events_conducted": events_conducted,
        "funds_utilized": funds_utilized,
    }


def upsert_report(payload: Dict[str, Any]) -> str:
    record = (
        Report.query.filter_by(ngo_id=payload["ngo_id"], month=payload["month"])
        .with_for_update(read=False)
        .first()
    )

    if record:
        record.people_helped = payload["people_helped"]
        record.events_conducted = payload["events_conducted"]
        record.funds_utilized = payload["funds_utilized"]
        status = "updated"
    else:
        record = Report(**payload)
        db.session.add(record)
        status = "created"

    db.session.commit()
    return status


def parse_csv_row(raw_row: Dict[str, Any]) -> Dict[str, Any]:
    row = normalize_row_keys(raw_row)
    payload = {
        "ngoId": row.get("ngoid") or row.get("ngo_id") or row.get("ngo id"),
        "month": row.get("month"),
        "peopleHelped": row.get("peoplehelped")
        or row.get("people_helped")
        or row.get("people helped"),
        "eventsConducted": row.get("eventsconducted")
        or row.get("events_conducted")
        or row.get("events conducted"),
        "fundsUtilized": row.get("fundsutilized")
        or row.get("funds_utilized")
        or row.get("funds utilized"),
    }
    return clean_payload(payload)


def process_bulk_upload(app: Flask, job_id: str, csv_data: str) -> None:
    with app.app_context():
        job = UploadJob.query.get(job_id)
        if not job:
            return

        try:
            reader = csv.DictReader(io.StringIO(csv_data))
            rows = list(reader)
            job.total_rows = len(rows)
            job.status = "processing"
            db.session.commit()

            failed_details: List[str] = []

            for index, raw_row in enumerate(rows, start=1):
                try:
                    cleaned = parse_csv_row(raw_row)
                    upsert_report(cleaned)
                    job.successful_rows += 1
                except Exception as exc:  # pylint: disable=broad-except
                    job.failed_rows += 1
                    failed_details.append(f"Row {index}: {str(exc)}")

                job.processed_rows += 1
                job.failed_details = json.dumps(failed_details[:200])
                db.session.commit()

            job.status = "completed"
            db.session.commit()
        except Exception as exc:  # pylint: disable=broad-except
            job.status = "failed"
            job.error_message = str(exc)
            db.session.commit()


def register_routes(app: Flask) -> None:
    @app.post("/api/auth/login")
    @swag_from(
        {
            "tags": ["Auth"],
            "parameters": [
                {
                    "in": "body",
                    "name": "body",
                    "required": True,
                    "schema": {
                        "type": "object",
                        "required": ["username", "password"],
                        "properties": {
                            "username": {"type": "string", "example": "User"},
                            "password": {"type": "string", "example": "Password"},
                        },
                    },
                }
            ],
            "responses": {
                200: {
                    "description": "Authenticated successfully",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "accessToken": {"type": "string"},
                            "user": {
                                "type": "object",
                                "properties": {
                                    "username": {"type": "string"},
                                    "role": {"type": "string", "example": "user"},
                                },
                            },
                        },
                    },
                },
                401: {"description": "Invalid credentials"},
            },
        }
    )
    def login() -> Any:
        payload = request.get_json(silent=True) or {}
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))

        user = USERS.get(username)
        if not user or user["password"] != password:
            return jsonify({"error": "Invalid username or password."}), 401

        token = create_access_token(username, user["role"])
        return (
            jsonify(
                {
                    "accessToken": token,
                    "user": {"username": username, "role": user["role"]},
                }
            ),
            200,
        )

    @app.get("/api/auth/me")
    @require_auth()
    def me() -> Any:
        return jsonify({"user": request.user}), 200

    @app.get("/api/health")
    @swag_from(
        {
            "tags": ["Health"],
            "responses": {
                200: {
                    "description": "Service health status",
                    "schema": {
                        "type": "object",
                        "properties": {"status": {"type": "string", "example": "ok"}},
                    },
                }
            },
        }
    )
    def health() -> Any:
        return jsonify({"status": "ok"})

    @app.post("/api/reports")
    @app.post("/api/report")
    @require_auth(["user", "admin"])
    @swag_from(
        {
            "tags": ["Reports"],
            "parameters": [
                {
                    "in": "body",
                    "name": "body",
                    "required": True,
                    "schema": {
                        "type": "object",
                        "required": [
                            "ngoId",
                            "month",
                            "peopleHelped",
                            "eventsConducted",
                            "fundsUtilized",
                        ],
                        "properties": {
                            "ngoId": {"type": "string", "example": "NGO-1001"},
                            "month": {"type": "string", "example": "2026-04"},
                            "peopleHelped": {"type": "integer", "example": 120},
                            "eventsConducted": {"type": "integer", "example": 4},
                            "fundsUtilized": {"type": "number", "example": 55000.5},
                        },
                    },
                }
            ],
            "responses": {
                201: {
                    "description": "Report created",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "message": {"type": "string"},
                            "result": {"type": "string", "example": "created"},
                        },
                    },
                },
                200: {
                    "description": "Report updated (idempotent upsert)",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "message": {"type": "string"},
                            "result": {"type": "string", "example": "updated"},
                        },
                    },
                },
                400: {"description": "Validation error"},
            },
        }
    )
    def create_report() -> Any:
        try:
            payload = clean_payload(request.get_json(silent=True) or {})
            result = upsert_report(payload)
            status_code = 201 if result == "created" else 200
            return (
                jsonify(
                    {
                        "message": "Report saved successfully.",
                        "result": result,
                    }
                ),
                status_code,
            )
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"error": str(exc)}), 400
        except Exception:  # pylint: disable=broad-except
            db.session.rollback()
            return jsonify({"error": "Unable to save report right now."}), 500

    @app.post("/api/reports/bulk")
    @app.post("/reports/upload")
    @require_auth(["user", "admin"])
    @swag_from(
        {
            "tags": ["Bulk Upload"],
            "consumes": ["multipart/form-data"],
            "parameters": [
                {
                    "name": "file",
                    "in": "formData",
                    "type": "file",
                    "required": True,
                    "description": "CSV file with NGO monthly reports",
                }
            ],
            "responses": {
                202: {
                    "description": "Upload accepted; processing runs asynchronously",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "jobId": {
                                "type": "string",
                                "example": "de305d54-75b4-431b-adb2-eb6b9e546014",
                            }
                        },
                    },
                },
                400: {"description": "Missing/invalid CSV"},
            },
        }
    )
    def upload_reports() -> Any:
        file = request.files.get("file")
        if not file:
            return jsonify({"error": "CSV file is required."}), 400
        if not file.filename.lower().endswith(".csv"):
            return jsonify({"error": "Only CSV files are supported."}), 400

        try:
            csv_data = file.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify({"error": "CSV must be UTF-8 encoded."}), 400

        job_id = str(uuid.uuid4())
        job = UploadJob(job_id=job_id, status="queued")
        db.session.add(job)
        db.session.commit()

        executor.submit(process_bulk_upload, app, job_id, csv_data)
        return jsonify({"jobId": job_id}), 202

    @app.get("/api/reports/bulk/sample-csv")
    @app.get("/reports/upload/sample-csv")
    @require_auth(["user", "admin"])
    @swag_from(
        {
            "tags": ["Bulk Upload"],
            "produces": ["text/csv"],
            "responses": {
                200: {
                    "description": "Download sample CSV template",
                }
            },
        }
    )
    def download_sample_csv() -> Any:
        sample_rows = [
            "ngoId,month,peopleHelped,eventsConducted,fundsUtilized",
            "NGO-1001,2026-04,120,4,55000.50",
            "NGO-1002,2026-04,75,2,23000.00",
        ]
        csv_content = "\n".join(sample_rows)
        return Response(
            csv_content,
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=sample_reports.csv"
            },
        )

    @app.get("/api/reports/jobs/<job_id>")
    @require_auth(["user", "admin"])
    @swag_from(
        {
            "tags": ["Bulk Upload"],
            "parameters": [
                {
                    "name": "job_id",
                    "in": "path",
                    "type": "string",
                    "required": True,
                    "description": "Bulk upload job ID",
                }
            ],
            "responses": {
                200: {
                    "description": "Current async job status",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "jobId": {"type": "string"},
                            "status": {
                                "type": "string",
                                "example": "processing",
                            },
                            "totalRows": {"type": "integer"},
                            "processedRows": {"type": "integer"},
                            "successfulRows": {"type": "integer"},
                            "failedRows": {"type": "integer"},
                            "failedDetails": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                    },
                },
                404: {"description": "Job not found"},
            },
        }
    )
    def job_status(job_id: str) -> Any:
        job = UploadJob.query.get(job_id)
        if not job:
            return jsonify({"error": "Job not found."}), 404

        payload = serialize_job(job)
        if job.status == "failed" and job.error_message:
            payload["errorMessage"] = job.error_message
        return jsonify(payload), 200

    @app.get("/api/reports/summary")
    @app.get("/dashboard")
    @require_auth(["admin"])
    @swag_from(
        {
            "tags": ["Dashboard"],
            "parameters": [
                {
                    "name": "month",
                    "in": "query",
                    "type": "string",
                    "required": True,
                    "description": "Month in YYYY-MM format",
                    "example": "2026-04",
                }
            ],
            "responses": {
                200: {
                    "description": "Monthly aggregate summary",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "totalNgosReporting": {"type": "integer"},
                            "totalPeopleHelped": {"type": "integer"},
                            "totalEventsConducted": {"type": "integer"},
                            "totalFundsUtilized": {"type": "number"},
                        },
                    },
                },
                400: {"description": "Invalid month format"},
            },
        }
    )
    def summary() -> Any:
        month = str(request.args.get("month", "")).strip()
        if not validate_month(month):
            return jsonify({"error": "month query param must be YYYY-MM."}), 400

        results = (
            db.session.query(
                func.count(func.distinct(Report.ngo_id)).label("total_ngos_reporting"),
                func.coalesce(func.sum(Report.people_helped), 0).label(
                    "total_people_helped"
                ),
                func.coalesce(func.sum(Report.events_conducted), 0).label(
                    "total_events_conducted"
                ),
                func.coalesce(func.sum(Report.funds_utilized), 0.0).label(
                    "total_funds_utilized"
                ),
            )
            .filter(Report.month == month)
            .first()
        )

        return (
            jsonify(
                {
                    "totalNgosReporting": int(results.total_ngos_reporting or 0),
                    "totalPeopleHelped": int(results.total_people_helped or 0),
                    "totalEventsConducted": int(
                        results.total_events_conducted or 0
                    ),
                    "totalFundsUtilized": float(results.total_funds_utilized or 0.0),
                }
            ),
            200,
        )


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
