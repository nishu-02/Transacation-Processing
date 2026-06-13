import logging
import time
from typing import List, Dict, Any, Optional
import httpx
from google import genai
from google.genai import types
from app.config import settings

logger = logging.getLogger(__name__)

def get_mock_category(merchant: str) -> str:
    m = merchant.lower() if merchant else ""
    if any(k in m for k in ["swiggy", "zomato", "restaurant", "food"]):
        return "Food"
    elif any(k in m for k in ["amazon", "flipkart", "myntra", "shopping"]):
        return "Shopping"
    elif any(k in m for k in ["irctc", "makemytrip", "travel", "flight", "booking"]):
        return "Travel"
    elif any(k in m for k in ["ola", "uber", "transport", "cab"]):
        return "Transport"
    elif any(k in m for k in ["jio", "recharge", "electricity", "water", "utility"]):
        return "Utilities"
    elif any(k in m for k in ["atm", "hdfc atm", "cash", "withdrawal"]):
        return "Cash Withdrawal"
    elif any(k in m for k in ["bookmyshow", "netflix", "entertainment", "movie"]):
        return "Entertainment"
    else:
        return "Other"

def get_mock_narrative_and_risk(
    total_spend_inr: float,
    total_spend_usd: float,
    top_merchants: List[str],
    anomaly_count: int
) -> Dict[str, Any]:
    merchants_str = ", ".join(top_merchants) if top_merchants else "various merchants"
    narrative = (
        f"Transactions show a total spend of INR {total_spend_inr:,.2f} and USD {total_spend_usd:,.2f}. "
        f"The most frequent spending occurred at {merchants_str}. "
        f"A total of {anomaly_count} anomalies were flagged, which requires close monitoring."
    )
    if anomaly_count > 5:
        risk_level = "high"
    elif anomaly_count > 0:
        risk_level = "medium"
    else:
        risk_level = "low"
    
    return {
        "total_spend_inr": total_spend_inr,
        "total_spend_usd": total_spend_usd,
        "top_merchants": top_merchants,
        "anomaly_count": anomaly_count,
        "narrative": narrative,
        "risk_level": risk_level
    }

def call_gemini_api(prompt: str, json_mode: bool = True) -> str:
    """
    Calls Gemini API using the latest google-genai SDK with 3 retries and exponential backoff.
    Raises Exception if API call fails.
    """
    api_key = settings.GEMINI_API_KEY
    if not api_key or api_key.strip().lower() == "mock":
        raise ValueError("Mock key configuration; skipping API call.")

    max_retries = 3
    delay = 2.0
    
    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"Calling Google GenAI API (attempt {attempt}/{max_retries})...")
            client = genai.Client(api_key=api_key)
            
            config = types.GenerateContentConfig(
                response_mime_type="application/json" if json_mode else "text/plain"
            )
            
            response = client.models.generate_content(
                model='gemini-2.5-flash-lite',
                contents=prompt,
                config=config
            )
            
            if response.text:
                return response.text
            else:
                raise Exception("Empty response text from Gemini API")
                
        except Exception as e:
            logger.warning(f"Error on attempt {attempt}: {str(e)}")
            if attempt == max_retries:
                raise e
            time.sleep(delay)
            delay *= 2.0  # Exponential backoff

    raise Exception("Failed to call Gemini API after retries.")

def classify_transactions_llm(transactions: List[Dict[str, Any]]) -> Dict[str, str]:
    """
    Classifies transactions without category.
    Returns mapping from transaction index/id to category name.
    """
    if not transactions:
        return {}

    # If key is mock, use local classification rules
    if not settings.GEMINI_API_KEY or settings.GEMINI_API_KEY.strip().lower() == "mock":
        logger.info("Using mock classification rules.")
        return {str(tx.get("id")): get_mock_category(tx.get("merchant")) for tx in transactions}

    # Prepare prompt
    tx_list_str = "\n".join([
        f"- ID: {tx.get('id')}, Merchant: {tx.get('merchant')}, Amount: {tx.get('amount')}, Currency: {tx.get('currency')}, Notes: {tx.get('notes')}"
        for tx in transactions
    ])
    
    prompt = f"""
You are a financial assistant. Categorize each transaction into exactly one of the following categories:
Food, Shopping, Travel, Transport, Utilities, Cash Withdrawal, Entertainment, or Other.

Return your response strictly as a JSON object mapping the string ID to the assigned category name. Do not include any extra fields or markdown syntax.

Transactions:
{tx_list_str}
"""
    
    try:
        response_text = call_gemini_api(prompt, json_mode=True)
        import json
        mapping = json.loads(response_text)
        # Clean mapping keys and values
        return {str(k): str(v).strip() for k, v in mapping.items()}
    except Exception as e:
        logger.error(f"LLM Classification failed: {e}. Falling back to mock classification.")
        # Re-raise so tasks can mark llm_failed=True, but let's log the error.
        raise e

def generate_narrative_summary_llm(
    total_spend_inr: float,
    total_spend_usd: float,
    top_merchants: List[str],
    anomaly_count: int,
    transactions_preview: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Generates spending narrative and risk level using LLM.
    Returns dict containing fields: total_spend_inr, total_spend_usd, top_merchants, anomaly_count, narrative, risk_level.
    """
    # If key is mock, use local generator
    if not settings.GEMINI_API_KEY or settings.GEMINI_API_KEY.strip().lower() == "mock":
        logger.info("Using mock narrative generator.")
        return get_mock_narrative_and_risk(total_spend_inr, total_spend_usd, top_merchants, anomaly_count)

    tx_preview_str = "\n".join([
        f"- Merchant: {tx.get('merchant')}, Amount: {tx.get('amount')} {tx.get('currency')}, Anomaly: {tx.get('is_anomaly')}, Reason: {tx.get('anomaly_reason')}"
        for tx in transactions_preview[:20]  # limit preview
    ])

    prompt = f"""
You are a financial analyst. Generate a spending summary and risk report based on the following pre-calculated transaction metrics:

- Total Spend in INR: {total_spend_inr}
- Total Spend in USD: {total_spend_usd}
- Top 3 Merchants: {", ".join(top_merchants)}
- Anomaly Count: {anomaly_count}

Here is a preview of the transactions:
{tx_preview_str}

Please generate:
1. A 2-3 sentence narrative summarizing the spending patterns, highlighting major merchants and note any risk concerning the anomalies.
2. A risk level assessment ('low', 'medium', or 'high').

Return your response strictly as a JSON object with the following fields:
- total_spend_inr: (float, copy the value {total_spend_inr})
- total_spend_usd: (float, copy the value {total_spend_usd})
- top_merchants: (array of strings, copy the values {top_merchants})
- anomaly_count: (int, copy the value {anomaly_count})
- narrative: (string, your 2-3 sentence spending narrative)
- risk_level: (string, either "low", "medium", or "high")
"""

    try:
        response_text = call_gemini_api(prompt, json_mode=True)
        import json
        result = json.loads(response_text)
        return result
    except Exception as e:
        logger.error(f"LLM Narrative Summary failed: {e}. Falling back to mock generator.")
        raise e
