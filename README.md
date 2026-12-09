# ROS Prototype v0.1

## Run on Windows
1. Extract the ZIP and open the folder in VS Code.
2. Open **Terminal → New Terminal**.
3. Create a virtual environment:
   `py -m venv .venv`
4. Activate it:
   ` .\\.venv\\Scripts\\Activate.ps1`
5. Install dependencies:
   `python -m pip install -r requirements.txt`
6. Run:
   `python -m streamlit run app.py`
7. Open the local URL printed in the terminal, usually `http://localhost:8501`.

If `py` is not recognized, use `python` instead. If PowerShell blocks activation, use Command Prompt and run `.venv\\Scripts\\activate.bat`.

## Included in v0.1
- Create projects with unique project codes
- Add and view papers, evidence, analyses, research gaps and research questions
- Link questions to gaps
- Basic traceability view
- CSV exports and SQLite backup

## Not yet included
- Importing the existing ROS Excel workbook
- Editing/deleting all record types
- Full paper-gap link editor and complete traceability
- AI-assisted gap discovery or automatic paper extraction
- Cloud sync or multi-user access

The existing thesis project code should remain **ROS-001**. This starter creates a new local database; it does not yet import existing workbook data.
