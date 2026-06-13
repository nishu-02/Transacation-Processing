from datetime import datetime
from typing import List, Dict, Any, Optional
from pydantic import BaseModel

# Transaction Schemas
class TransactionBase(BaseModel):
    txn_id: Optional[str] = None
    date: Optional[str] = None
    merchant: Optional[str] = None
    amount: Optional[float] = None
    currency: Optional[str] = None
    status: Optional[str] = None
    category: Optional[str] = None
    account_id: Optional[str] = None
    is_anomaly: bool = False
    anomaly_reason: Optional[str] = None
    llm_category: Optional[str] = None
    llm_failed: bool = False

class TransactionResponse(TransactionBase):
    id: int
    job_id: str

    class Config:
        from_attributes = True

# Job Summary Schemas
class JobSummaryResponse(BaseModel):
    total_spend_inr: float
    total_spend_usd: float
    top_merchants: Optional[List[str]] = []
    anomaly_count: int
    narrative: Optional[str] = None
    risk_level: Optional[str] = None

    class Config:
        from_attributes = True

# Job Schemas
class JobBase(BaseModel):
    id: str
    filename: str
    status: str
    row_count_raw: Optional[int] = None
    row_count_clean: Optional[int] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None

class JobResponse(JobBase):
    class Config:
        from_attributes = True

class JobStatusResponse(BaseModel):
    id: str
    status: str
    summary: Optional[JobSummaryResponse] = None

    class Config:
        from_attributes = True

# Results Schema
class CategorySpend(BaseModel):
    inr: float = 0.0
    usd: float = 0.0

class JobResultsResponse(BaseModel):
    job_id: str
    status: str
    filename: str
    row_count_raw: Optional[int] = None
    row_count_clean: Optional[int] = None
    cleaned_transactions: List[TransactionResponse]
    flagged_anomalies: List[TransactionResponse]
    per_category_spend: Dict[str, CategorySpend]
    narrative_summary: Optional[JobSummaryResponse] = None

    class Config:
        from_attributes = True
