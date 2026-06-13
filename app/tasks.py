import csv
import logging
import os
from datetime import datetime, timezone
from collections import defaultdict
from typing import Dict, List, Any

from celery import shared_task
from app.database import SessionLocal
from app.models import Job, Transaction, JobSummary
from app.llm import classify_transactions_llm, generate_narrative_summary_llm, get_mock_narrative_and_risk, get_mock_category
from app.worker import celery_app

logger = logging.getLogger(__name__)

def parse_date(date_str: str) -> str:
    """Normalise date format to ISO 8601 (YYYY-MM-DD)."""
    date_str = date_str.strip()
    for fmt in ('%d-%m-%Y', '%Y/%m/%d', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(date_str, fmt)
            return dt.date().isoformat()
        except ValueError:
            continue
    return date_str  # Return original if parsing fails

def parse_amount(amount_str: str) -> float:
    """Strip currency symbols and return float amount."""
    clean_str = amount_str.strip().replace('$', '')
    try:
        return float(clean_str)
    except ValueError:
        return 0.0

def calculate_median(values: List[float]) -> float:
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    mid = n // 2
    if n % 2 == 1:
        return sorted_vals[mid]
    else:
        return (sorted_vals[mid - 1] + sorted_vals[mid]) / 2.0

@celery_app.task(name="app.tasks.process_transaction_csv")
def process_transaction_csv(job_id: str, file_path: str):
    logger.info(f"Starting processing for job {job_id} using file {file_path}")
    db = SessionLocal()
    
    # Update status to processing
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        logger.error(f"Job {job_id} not found in database.")
        db.close()
        return
        
    job.status = "processing"
    db.commit()

    try:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Uploaded CSV file not found at {file_path}")
            
        raw_rows = []
        with open(file_path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Filter out completely empty lines
                if any(row.values()):
                    raw_rows.append(row)

        row_count_raw = len(raw_rows)
        logger.info(f"Parsed {row_count_raw} raw rows from CSV.")
        
        job.row_count_raw = row_count_raw
        db.commit()

        if row_count_raw == 0:
            job.status = "completed"
            job.row_count_clean = 0
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            
            # Create an empty summary
            summary = JobSummary(
                job_id=job_id,
                total_spend_inr=0.0,
                total_spend_usd=0.0,
                top_merchants=[],
                anomaly_count=0,
                narrative="No transactions found in the uploaded file.",
                risk_level="low"
            )
            db.add(summary)
            db.commit()
            db.close()
            return

        # Step a) Data Cleaning & Deduplication
        cleaned_rows = []
        seen_rows = set()
        
        for idx, row in enumerate(raw_rows):
            txn_id = (row.get("txn_id") or "").strip()
            date_raw = (row.get("date") or "").strip()
            merchant = (row.get("merchant") or "").strip()
            amount_raw = (row.get("amount") or "").strip()
            currency_raw = (row.get("currency") or "").strip()
            status_raw = (row.get("status") or "").strip()
            category_raw = (row.get("category") or "").strip()
            account_id = (row.get("account_id") or "").strip()
            notes = (row.get("notes") or "").strip()

            # Normalise
            clean_date = parse_date(date_raw)
            clean_amount = parse_amount(amount_raw)
            clean_currency = currency_raw.upper() if currency_raw else "INR"
            clean_status = status_raw.upper() if status_raw else "PENDING"
            
            # Set categories
            has_original_category = bool(category_raw)
            clean_category = category_raw if has_original_category else "Uncategorised"

            # Create a comparison tuple for exact duplicate detection
            # (using normalized versions ensures we catch minor format duplicates)
            row_tuple = (
                txn_id,
                clean_date,
                merchant.lower(),
                clean_amount,
                clean_currency,
                clean_status,
                clean_category.lower(),
                account_id.lower(),
                notes.lower()
            )

            if row_tuple in seen_rows:
                logger.info(f"Duplicate row skipped at index {idx}: txn_id={txn_id}")
                continue
                
            seen_rows.add(row_tuple)
            
            cleaned_rows.append({
                "txn_id": txn_id,
                "date": clean_date,
                "merchant": merchant,
                "amount": clean_amount,
                "currency": clean_currency,
                "status": clean_status,
                "category": clean_category,
                "account_id": account_id,
                "notes": notes,
                "has_original_category": has_original_category
            })

        row_count_clean = len(cleaned_rows)
        logger.info(f"After cleaning and deduplication: {row_count_clean} unique rows.")

        # Step b) Anomaly Detection
        # 1. Calculate median amount per account_id
        account_amounts = defaultdict(list)
        for r in cleaned_rows:
            if r["account_id"]:
                account_amounts[r["account_id"]].append(r["amount"])
                
        account_medians = {}
        for acc_id, amts in account_amounts.items():
            account_medians[acc_id] = calculate_median(amts)
            logger.info(f"Account {acc_id} median amount: {account_medians[acc_id]}")

        # 2. Flag anomalies
        for r in cleaned_rows:
            r["is_anomaly"] = False
            reasons = []
            
            # Median Outlier Check: exceeds 3x median
            acc_id = r["account_id"]
            if acc_id and acc_id in account_medians:
                median_amt = account_medians[acc_id]
                if median_amt > 0 and r["amount"] > 3 * median_amt:
                    reasons.append("Amount exceeds 3x account median")
                    
            # USD currency with domestic brand check
            merchant_lower = r["merchant"].lower() if r["merchant"] else ""
            is_domestic_brand = any(brand in merchant_lower for brand in ["swiggy", "ola", "irctc"])
            if r["currency"] == "USD" and is_domestic_brand:
                reasons.append(f"USD currency used for domestic merchant ({r['merchant']})")
                
            if reasons:
                r["is_anomaly"] = True
                r["anomaly_reason"] = "; ".join(reasons)
                logger.info(f"Flagged anomaly: txn_id={r['txn_id']}, merchant={r['merchant']}, reason={r['anomaly_reason']}")
            else:
                r["anomaly_reason"] = None

        # Step c) LLM Classification for missing categories
        missing_category_txs = []
        for idx, r in enumerate(cleaned_rows):
            if not r["has_original_category"] or r["category"] == "Uncategorised":
                # We need to classify this row
                missing_category_txs.append({
                    "id": idx,  # Use index as temporary ID for LLM tracking
                    "merchant": r["merchant"],
                    "amount": r["amount"],
                    "currency": r["currency"],
                    "notes": r["notes"]
                })

        llm_categories_map = {}
        llm_failed = False
        
        if missing_category_txs:
            logger.info(f"Calling LLM to classify {len(missing_category_txs)} transactions.")
            try:
                # LLM helper includes 3 retries and exponential backoff
                llm_categories_map = classify_transactions_llm(missing_category_txs)
                logger.info("LLM classification completed successfully.")
            except Exception as e:
                logger.error(f"All LLM classification retries failed: {e}. Marking batch as llm_failed.")
                llm_failed = True

        # Apply LLM classification results to rows
        for idx, r in enumerate(cleaned_rows):
            r["llm_failed"] = False
            r["llm_category"] = None
            
            if not r["has_original_category"] or r["category"] == "Uncategorised":
                if llm_failed:
                    r["llm_failed"] = True
                else:
                    # Get value from LLM mapping
                    cat_val = llm_categories_map.get(str(idx))
                    if cat_val:
                        # Standardize to allowed categories or keep as is
                        allowed_categories = {
                            "Food", "Shopping", "Travel", "Transport", "Utilities", 
                            "Cash Withdrawal", "Entertainment", "Other"
                        }
                        if cat_val in allowed_categories:
                            r["category"] = cat_val
                        else:
                            # Fallback if LLM outputted something close but not exact
                            matched = None
                            for allowed in allowed_categories:
                                if allowed.lower() == cat_val.lower():
                                    matched = allowed
                                    break
                            r["category"] = matched if matched else "Other"
                        
                        r["llm_category"] = r["category"]
                        r["llm_raw_response"] = f"LLM assigned category: {cat_val}"
                    else:
                        # In case LLM didn't return this index, fall back to mock classification logic
                        # but don't mark as llm_failed unless everything failed
                        fallback_cat = get_mock_category(r["merchant"])
                        r["category"] = fallback_cat
                        r["llm_category"] = fallback_cat
                        r["llm_raw_response"] = f"Mock classification fallback: {fallback_cat}"

        # Step d) Calculate structured stats and LLM Narrative Summary
        total_spend_inr = sum(r["amount"] for r in cleaned_rows if r["currency"] == "INR")
        total_spend_usd = sum(r["amount"] for r in cleaned_rows if r["currency"] == "USD")
        anomaly_count = sum(1 for r in cleaned_rows if r["is_anomaly"])
        
        # Calculate top 3 merchants by transaction count
        merchant_counts = defaultdict(int)
        for r in cleaned_rows:
            if r["merchant"]:
                merchant_counts[r["merchant"]] += 1
        top_merchants_sorted = sorted(merchant_counts.items(), key=lambda x: x[1], reverse=True)
        top_merchants = [m[0] for m in top_merchants_sorted[:3]]

        logger.info(f"Stats - INR: {total_spend_inr}, USD: {total_spend_usd}, Anomalies: {anomaly_count}, Top Merchants: {top_merchants}")

        # Make LLM call for narrative summary
        narrative_result = {}
        try:
            # Send preview of transactions to help context
            tx_preview = [{
                "merchant": r["merchant"],
                "amount": r["amount"],
                "currency": r["currency"],
                "is_anomaly": r["is_anomaly"],
                "anomaly_reason": r["anomaly_reason"]
            } for r in cleaned_rows]
            
            narrative_result = generate_narrative_summary_llm(
                total_spend_inr=total_spend_inr,
                total_spend_usd=total_spend_usd,
                top_merchants=top_merchants,
                anomaly_count=anomaly_count,
                transactions_preview=tx_preview
            )
            logger.info("LLM Narrative summary completed successfully.")
        except Exception as e:
            logger.error(f"All LLM narrative summary retries failed: {e}. Generating mock summary.")
            # Fallback to mock summary generator
            narrative_result = get_mock_narrative_and_risk(
                total_spend_inr=total_spend_inr,
                total_spend_usd=total_spend_usd,
                top_merchants=top_merchants,
                anomaly_count=anomaly_count
            )

        # Save all to Database
        # 1. Create Transaction DB objects
        db_transactions = []
        for r in cleaned_rows:
            tx = Transaction(
                job_id=job_id,
                txn_id=r["txn_id"] if r["txn_id"] else None,
                date=r["date"],
                merchant=r["merchant"],
                amount=r["amount"],
                currency=r["currency"],
                status=r["status"],
                category=r["category"],
                account_id=r["account_id"],
                is_anomaly=r["is_anomaly"],
                anomaly_reason=r["anomaly_reason"],
                llm_category=r.get("llm_category"),
                llm_raw_response=r.get("llm_raw_response"),
                llm_failed=r["llm_failed"]
            )
            db_transactions.append(tx)
        
        db.add_all(db_transactions)

        # 2. Create JobSummary DB object
        summary = JobSummary(
            job_id=job_id,
            total_spend_inr=narrative_result.get("total_spend_inr", total_spend_inr),
            total_spend_usd=narrative_result.get("total_spend_usd", total_spend_usd),
            top_merchants=narrative_result.get("top_merchants", top_merchants),
            anomaly_count=narrative_result.get("anomaly_count", anomaly_count),
            narrative=narrative_result.get("narrative", ""),
            risk_level=narrative_result.get("risk_level", "low").lower()
        )
        db.add(summary)

        # Update job to completed
        job.status = "completed"
        job.row_count_clean = row_count_clean
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
        logger.info(f"Job {job_id} successfully completed.")

    except Exception as e:
        logger.exception(f"Error processing job {job_id}: {str(e)}")
        db.rollback()
        
        job.status = "failed"
        job.error_message = str(e)
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    
    finally:
        db.close()
