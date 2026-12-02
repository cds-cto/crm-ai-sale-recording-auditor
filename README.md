# CRM-AI-SALE-RECORDING-AUDITOR

Batch job that pulls new sales-call recordings from the CRM, audits each one for
compliance, logs the result to MongoDB and reports it to Make.com (Google Sheet).

## How the audit works (in code - no more n8n)

The audit used to run in an n8n workflow (`/webhook/sales-order-audit`). It now runs
inside this repo, with the same inputs and the same output, so Mongo, the transcript
link and the Make.com sheet keep working unchanged.

| Step | File | What it does |
|---|---|---|
| 1 | `src/service.py` | Gets the recording URL, weighted settlement % and estimated pay-off from the CRM |
| 2 | `src/deepgram_service.py` | Deepgram speech-to-text with speaker labels (`[MM:SS] Speaker N: ...`) |
| 3 | `src/compliance_audit_service.py` | OpenAI audit of the transcript against `src/audit_rules.json` (structured JSON output) |
| 4 | `src/auditor_service.py` | Glues 2 + 3 and returns `{error_code_list, transcript, duration}` |

Rule codes/messages in `audit_rules.json` match what n8n returned (E100-E127, S105-S107,
F100, F101). Edit that file to change a rule - no code change needed. Placeholders:
`{company_name}`, `{average_settle_percentage}`, `{max_savings_percentage}`,
`{estimated_pay_off_amount}`, `{client_name}`.

Failure handling:
- Corrupt/unsupported audio -> logged to Mongo as `X101` (not retried).
- Network errors / rate limits -> Google Chat failure alert, nothing logged, retried next run.
- No speech detected -> `F100` with "No speech detected in the recording."

## Config (`src/config.ini`, not committed)

```ini
[OPENAI]
OPENAI_API_KEY = ...
MODEL_NAME = gpt-4o

[DEEPGRAM]
API_KEY = ...          ; required
MODEL = nova-3
LANGUAGE = en          ; or "multi" for English/Spanish

[AUDITOR]
LLM_MODEL =            ; optional override of [OPENAI] MODEL_NAME
TRANSCRIPT_ENCODING = base64   ; or "plain"
```

## Test one recording (no SQL / Mongo / Make.com)

```bash
python src/auditor_service.py "<recording url>" --company "Better Future Finance" \
    --pct 47 --payoff 39128 --first Jane --last Doe --name call.mp3
```

## Dry run of the whole job

Reads SQL, the CRM and Mongo and audits every recording, but writes nothing (no Mongo log, no Make.com, no Google Chat):

```bash
docker compose build
docker compose run --rm -e DRY_RUN=1 app
```

## Run

```bash
docker compose up --build -d      # or: python src/main.py
```
