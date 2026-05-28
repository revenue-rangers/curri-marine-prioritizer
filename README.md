# Curri Marine ICP Prioritizer — Scoring Engine

Scoring logic for a marine-vertical account prioritization tool built 
for Curri's GTM Engineer assignment.

## What this does
Reads enriched account data (exported from Clay), applies a transparent 
weighted scoring model, and outputs ranked, tiered accounts as JSON.

## Scoring model
- **ICP Fit (80%)**: business type, geographic fit, size proxy, delivery complexity
- **In-Market Boost (20%)**: seasonal urgency by state + month

## Pipeline
Clay (enrichment) → preprocess.py (scoring) → accounts.json → Next.js app

## Files
- `preprocess.py` — normalization, guardrails, scoring, tiering
- `data/msas.json` — top-50 US metro centroids for geographic scoring
- `data/seasonal-urgency.json` — marine seasonality by state/month
