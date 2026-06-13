import os
import shutil
from typing import List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, UploadFile, File, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, engine, get_db
from app.models import Job, Transaction, JobSummary
from app.schemas import (
    JobResponse,
    JobStatusResponse,
    JobResultsResponse,
    CategorySpend,
    JobSummaryResponse
)
from app.tasks import process_transaction_csv

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure database tables exist
    Base.metadata.create_all(bind=engine)
    # Ensure upload directory exists
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    yield

app = FastAPI(
    title="AI-Powered Transaction Processing Pipeline",
    description="Backend API for uploading and processing transaction CSVs using Gemini LLM.",
    version="1.0.0",
    lifespan=lifespan
)

@app.post("/jobs/upload", status_code=202)
def upload_transactions(
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """
    Accepts a CSV file upload. Validates it, creates a Job record with status='pending',
    enqueues the processing task, and returns the job ID immediately.
    """
    # Validate file format (simple extension check)
    if not file.filename.endswith(".csv"):
        raise HTTPException(
            status_code=400,
            detail="Invalid file format. Only CSV files are accepted."
        )

    # Create pending Job record in database
    db_job = Job(filename=file.filename, status="pending")
    db.add(db_job)
    db.commit()
    db.refresh(db_job)

    # Save uploaded file to shared volume
    file_path = os.path.join(settings.UPLOAD_DIR, f"{db_job.id}.csv")
    try:
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        db_job.status = "failed"
        db_job.error_message = f"Failed to save uploaded file: {str(e)}"
        db.commit()
        raise HTTPException(
            status_code=500,
            detail=f"Could not save file upload: {str(e)}"
        )

    # Trigger background task asynchronously
    process_transaction_csv.delay(db_job.id, file_path)

    return {"job_id": db_job.id, "status": "pending", "filename": file.filename}

@app.get("/jobs/{job_id}/status", response_model=JobStatusResponse)
def get_job_status(job_id: str, db: Session = Depends(get_db)):
    """
    Returns the current status of the job: pending, processing, completed, or failed.
    If completed, also includes a summary field with high-level stats.
    """
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    response_data = {
        "id": job.id,
        "status": job.status,
        "summary": None
    }

    if job.status == "completed" and job.summary:
        response_data["summary"] = job.summary

    return response_data

@app.get("/jobs/{job_id}/results", response_model=JobResultsResponse)
def get_job_results(job_id: str, db: Session = Depends(get_db)):
    """
    Returns the full structured output: cleaned transactions list, flagged anomalies,
    per-category spend breakdown, and the LLM-generated narrative summary.
    """
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status != "completed":
        raise HTTPException(
            status_code=400,
            detail=f"Job is not completed yet. Current status: {job.status}"
        )

    # Fetch transactions and anomalies
    transactions = db.query(Transaction).filter(Transaction.job_id == job_id).all()
    anomalies = [tx for tx in transactions if tx.is_anomaly]

    # Calculate per-category spend breakdown dynamically
    category_spend_map = {}
    for tx in transactions:
        category = tx.category or "Uncategorised"
        if category not in category_spend_map:
            category_spend_map[category] = CategorySpend()
        
        if tx.currency == "INR":
            category_spend_map[category].inr += tx.amount or 0.0
        elif tx.currency == "USD":
            category_spend_map[category].usd += tx.amount or 0.0

    # Retrieve narrative summary
    summary_data = None
    if job.summary:
        summary_data = JobSummaryResponse(
            total_spend_inr=job.summary.total_spend_inr,
            total_spend_usd=job.summary.total_spend_usd,
            top_merchants=job.summary.top_merchants or [],
            anomaly_count=job.summary.anomaly_count,
            narrative=job.summary.narrative,
            risk_level=job.summary.risk_level
        )

    return {
        "job_id": job.id,
        "status": job.status,
        "filename": job.filename,
        "row_count_raw": job.row_count_raw,
        "row_count_clean": job.row_count_clean,
        "cleaned_transactions": transactions,
        "flagged_anomalies": anomalies,
        "per_category_spend": category_spend_map,
        "narrative_summary": summary_data
    }

@app.get("/jobs", response_model=List[JobResponse])
def list_jobs(
    status: Optional[str] = Query(None, description="Filter jobs by status"),
    db: Session = Depends(get_db)
):
    """
    Lists all jobs with their status, filename, row count, and created_at timestamp.
    Supports filtering via ?status= query parameter.
    """
    query = db.query(Job)
    if status:
        query = query.filter(Job.status == status.lower())
    
    # Order by creation date descending
    jobs = query.order_by(Job.created_at.desc()).all()
    return jobs
