# ROS deployment — Streamlit Community Cloud + Supabase

This package keeps the existing Streamlit interface and uses Supabase PostgreSQL for persistent records and the private `ros-files` bucket for PDFs.

## Before deploying

1. Apply `ROS_Supabase_Schema.sql` and `ROS_Supabase_Data_Migration.sql` to the Supabase project (already completed by the project owner).
2. Confirm all 12 table counts match the original SQLite database.
3. Confirm the private `ros-files` bucket contains the 10 `papers/` PDFs and `uploads/project_1/P001.pdf`.
4. Add the secrets below in Streamlit Community Cloud. Never commit real secrets to GitHub.

## Streamlit secrets

```toml
ROS_STORAGE_BACKEND = "supabase"
SUPABASE_DB_URL = "postgresql://..."
SUPABASE_URL = "https://<project-ref>.supabase.co"
SUPABASE_SERVICE_ROLE_KEY = "<service-role-key>"
GROQ_API_KEY = "<groq-api-key>"

[gmail]
webhook_url = "<optional-webhook-url>"
webhook_token = "<optional-webhook-token>"
```

Use a Supabase connection string supported by external applications (the Session pooler is a suitable choice where direct connections are unavailable). Keep the service-role key server-side only. The `ros-files` bucket must remain private.

## Local mode

When Supabase credentials are absent, the application continues to use its local `data/ros.db` SQLite database. Keep a separate backup of that database and the original PDFs.

## Cloud file behavior

- Existing paper PDFs are downloaded from `ros-files/papers/` into an ephemeral local cache when needed by the current Streamlit process.
- New paper PDFs uploaded through the app are written to Supabase Storage first; the local copy is only a cache.
- `uploads/project_1/P001.pdf` is preserved in Supabase Storage as an existing project attachment.
- The app's backup export is a CSV ZIP, not a raw PostgreSQL backup. Store exports privately.

## Validation status

Python compilation and focused SQL-adapter smoke tests have passed. A live end-to-end test against the owner's Supabase project still requires the owner to configure secrets in Streamlit Cloud; no credentials are included in this repository package.
