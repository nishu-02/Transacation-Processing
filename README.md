# AI-Powered Transaction Processing Pipeline

This repository implements an asynchronous transaction processing pipeline built with **FastAPI**, **Celery**, **Redis**, **PostgreSQL**, and the **Gemini 2.5 Flash Lite API** (using the new official `google-genai` SDK) as the LLM tool.

The pipeline ingests raw transaction CSV data (with dirty dates, currency formats, duplicate rows, missing categories, etc.), cleans the data, detects anomalies, batches LLM calls for category classification, and generates a narrative summary report.

---

## Technical Architecture

![Technical Architecture](./architecture.png)



### Request Lifecycle
1. **Upload**: The client uploads a CSV file via `POST /jobs/upload`. FastAPI saves the file locally in a shared volume, writes a `pending` Job record to PostgreSQL, enqueues a `process_transaction_csv` task to Celery via Redis, and immediately returns the `job_id`.
2. **Execution**: The Celery worker retrieves the task and:
   - Updates Job status to `processing`.
   - Cleans dates (ISO 8601), strips currency symbols, and removes exact duplicate rows.
   - Computes statistical medians per account to flag outliers, and flags currency-merchant anomalies (e.g. USD for domestic merchants).
   - Batches uncategorised rows and calls the Gemini API to classify them.
   - Computes overall job statistics and calls the Gemini API to produce a narrative spending summary and risk level.
   - Commits all transactions and the summary to PostgreSQL, and marks the Job as `completed`.
3. **Retrieval**: The client polls `GET /jobs/{job_id}/status` or retrieves full outputs using `GET /jobs/{job_id}/results`.

---

## Setup & Running Instructions

The entire system starts with a single command. No manual setup steps or database initialization are required.

### 1. Prerequisites
- Docker and Docker Compose installed.

### 2. Configure API Keys (Optional)
The system supports both the real Gemini API and a **smart mock fallback mode**. 
If you don't provide a key, or if `GEMINI_API_KEY` is set to `mock`, the worker automatically falls back to an intelligent rule-based heuristic that assigns valid categories and generates narratives, ensuring the pipeline completes successfully without external dependencies.

To use the live Gemini 2.5 Flash Lite model:
1. Open the `.env` file.
2. Replace `mock` with your Gemini API key:
   ```env
   GEMINI_API_KEY=AIzaSy...
   ```

### 3. Run the application
Start the database, redis, FastAPI backend, and Celery worker:
```bash
docker compose up --build
```
The FastAPI documentation will be available at: http://localhost:8000/docs

---

## API Endpoints & Example Curl Requests

For testing, you can use the `transactions.csv` file located in the project root.

### 1. Upload CSV File
Submit a CSV file. It returns a `job_id` and starts the processing asynchronously.
```bash
curl -X POST -F "file=@transactions.csv" http://localhost:8000/jobs/upload
```
**Example Response:**
```json
{
  "job_id": "c1f71f65-748a-4933-875f-2c7075677b10",
  "status": "pending",
  "filename": "transactions.csv"
}
```

### 2. Check Job Status
Check processing state (`pending`, `processing`, `completed`, `failed`). If completed, returns high-level stats.
```bash
curl http://localhost:8000/jobs/c1f71f65-748a-4933-875f-2c7075677b10/status
```
**Example Response:**
```json
{
  "id": "c1f71f65-748a-4933-875f-2c7075677b10",
  "status": "completed",
  "summary": {
    "total_spend_inr": 894321.45,
    "total_spend_usd": 41250.20,
    "top_merchants": ["Amazon", "Ola", "Swiggy"],
    "anomaly_count": 8,
    "narrative": "Transactions reflect substantial domestic spending on Amazon and Ola. High USD spending occurred on MakeMyTrip, with Swiggy and Ola USD transactions flagged as anomalies.",
    "risk_level": "medium"
  }
}
```

### 3. Retrieve Cleaned Results & Narrative
Get the full output including the list of cleaned transactions, flagged anomalies, spend per category breakdown, and the narrative summary.
```bash
curl http://localhost:8000/jobs/c1f71f65-748a-4933-875f-2c7075677b10/results
```

### 4. List All Jobs
List all processed jobs. Supports filtering by status: `/jobs?status=completed`.
```bash
curl http://localhost:8000/jobs
# Or with filter
curl http://localhost:8000/jobs?status=completed
```

---

## Resiliency & LLM Retries
- **Robust Error Handling**: The pipeline handles LLM downtime gracefully. If calls to Gemini fail, the system automatically retries **up to 3 times with exponential backoff**.
- **No-Fail Guarantee**: If all 3 retries fail, the transactions in that batch are marked as `llm_failed` and the pipeline continues to clean and process other metrics, ensuring the job itself successfully completes.

---
