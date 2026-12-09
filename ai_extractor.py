import io
import json
import os
import re
import sqlite3
from db_compat import IntegrityError, read_df

import pandas as pd
import streamlit as st
from groq import Groq
from pypdf import PdfReader

DEFAULT_MODEL = "openai/gpt-oss-120b"


def _get_groq_api_key() -> str:
    """Resolve Groq API key from Streamlit secrets or environment."""
    try:
        if "GROQ_API_KEY" in st.secrets and str(st.secrets["GROQ_API_KEY"]).strip():
            return str(st.secrets["GROQ_API_KEY"]).strip()
    except Exception:
        pass
    return (os.environ.get("GROQ_API_KEY") or "").strip()


def _get_next_evidence_code(conn, project_id: int) -> str:
    """Auto-generate next Evidence ID like E001, E002..."""
    cur = conn.cursor()
    cur.execute("SELECT evidence_code FROM evidence WHERE project_id=?", (project_id,))
    rows = cur.fetchall()
    max_num = 0
    for (code,) in rows:
        s = str(code or "").strip().upper()
        if s.startswith("E") and s[1:].isdigit():
            max_num = max(max_num, int(s[1:]))
    return f"E{max_num + 1:03d}"


def _clean_json_text(raw: str) -> str:
    """Strip optional markdown code fences if the model wraps JSON."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _extract_pdf_text(pdf_bytes: bytes | None, max_chars: int = 24000) -> str:
    """Extract text from PDF bytes for text-based chat models."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
        return ""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    chunks = []
    total = 0
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if not txt:
            continue
        piece = f"[Page {idx}]\n{txt}"
        if total + len(piece) > max_chars:
            chunks.append(piece[: max(0, max_chars - total)])
            break
        chunks.append(piece)
        total += len(piece)
    return "\n\n".join(chunks)


def extract_paper_insights(
    api_key: str,
    model_name: str,
    paper_title: str,
    paper_code: str,
    source_text: str,
    pdf_bytes: bytes | None = None,
) -> dict:
    """Call GroqCloud to extract structured findings, gaps, and candidate evidence claims."""
    client = Groq(api_key=api_key)

    combined_parts = []
    pdf_text = _extract_pdf_text(pdf_bytes)
    if pdf_text:
        combined_parts.append(f"Extracted PDF text:\n{pdf_text}")
    if source_text.strip():
        combined_parts.append(f"Source excerpt / notes:\n{source_text.strip()[:12000]}")
    combined_source = "\n\n".join(combined_parts)[:30000]

    prompt = f"""You are a rigorous academic research assistant helping a researcher analyze paper {paper_code} ("{paper_title}").
Extract structured research insights strictly grounded in the provided source text. Do not invent citations or facts not supported by the source.

Return ONLY valid JSON matching this exact structure:
{{
  "key_findings": "Concise synthesis of the main findings",
  "author_stated_gap": "Limitations or future work explicitly stated by the authors",
  "researcher_inferred_gap": "Potential research gap inferred from the limitations/findings",
  "candidate_evidence": [
    {{
      "claim": "Specific empirical or conceptual claim from the source",
      "page": "Page number or section if visible, else empty string",
      "notes": "Brief context or rationale"
    }}
  ]
}}

Source material:
{combined_source}
"""

    response = client.chat.completions.create(
        model=model_name,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.2,
    )

    content = response.choices[0].message.content or "{}"
    parsed = json.loads(_clean_json_text(content))
    if not isinstance(parsed, dict):
        raise ValueError("Model response was not a JSON object.")

    claims = parsed.get("candidate_evidence")
    if not isinstance(claims, list):
        claims = []

    cleaned_claims = []
    for item in claims:
        if isinstance(item, dict) and str(item.get("claim", "")).strip():
            cleaned_claims.append({
                "claim": str(item.get("claim", "")).strip(),
                "page": str(item.get("page", "") or "").strip(),
                "notes": str(item.get("notes", "") or "").strip(),
            })

    return {
        "key_findings": str(parsed.get("key_findings", "") or "").strip(),
        "author_stated_gap": str(parsed.get("author_stated_gap", "") or "").strip(),
        "researcher_inferred_gap": str(parsed.get("researcher_inferred_gap", "") or "").strip(),
        "candidate_evidence": cleaned_claims,
    }


def render_ai_extractor_tab(conn, pid: int, papers_folder):
    """Human-in-the-loop AI extraction UI for a selected paper."""
    st.markdown("### 🤖 AI-Assisted Extraction (Human-in-the-Loop)")
    st.caption(
        "Extract candidate findings, author-stated gaps, and evidence claims using GroqCloud. "
        "Nothing is saved to `ros.db` until you review, edit, and approve."
    )

    papers_df = read_df(
        conn,
        "SELECT id, paper_code, title, authors, year, findings, author_gap FROM papers WHERE project_id=? ORDER BY paper_code",
        params=(pid,),
    )
    if papers_df.empty:
        st.info("Add a paper in Literature Matrix first.")
        return

    api_key = _get_groq_api_key()
    c_cfg1, c_cfg2 = st.columns([2, 1])
    paper_labels = {
        f"{r.paper_code} — {r.title}": int(r.id) for r in papers_df.itertuples()
    }
    selected_label = c_cfg1.selectbox("Select Paper to Extract From", list(paper_labels.keys()), key=f"ai_paper_sel_{pid}")
    model_name = c_cfg2.text_input("Groq Model", value=DEFAULT_MODEL, key=f"ai_groq_model_{pid}")

    if not api_key:
        st.warning("No `GROQ_API_KEY` found in `.streamlit/secrets.toml` or environment variables.")

    paper_id = paper_labels[selected_label]
    p_rec = papers_df[papers_df["id"] == paper_id].iloc[0]
    p_code = str(p_rec["paper_code"]).strip()

    pdf_bytes = None
    matched_pdf_name = None
    if papers_folder and papers_folder.exists():
        matches = sorted(
            [
                f for f in papers_folder.glob("*.pdf")
                if f.stem.upper() == p_code.upper() or f.stem.upper().startswith(p_code.upper() + "_")
            ],
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
        if matches:
            raw_pdf = matches[0].read_bytes()
            if raw_pdf.startswith(b"%PDF-"):
                pdf_bytes = raw_pdf
                matched_pdf_name = matches[0].name

    if matched_pdf_name:
        st.caption(f"📎 Found attached PDF: `{matched_pdf_name}` (text will be extracted and sent to Groq if you run extraction).")
    else:
        st.caption("No local PDF matched for this paper ID; paste abstract, notes, or excerpt text below.")

    pasted_text = st.text_area(
        "Abstract / Notes / Paper Excerpt (Optional if PDF text is extracted)",
        height=160,
        placeholder="Paste abstract, key paragraphs, or reading notes here...",
        key=f"ai_source_text_{pid}_{paper_id}",
    )

    state_key = f"ai_extraction_result_{pid}_{paper_id}"
    if st.button("✨ Run AI Extraction", disabled=not api_key, key=f"ai_run_btn_{pid}_{paper_id}"):
        if not pdf_bytes and not pasted_text.strip():
            st.error("Attach/upload a PDF for this paper or paste text/notes first.")
        else:
            with st.spinner("Extracting structured insights with GroqCloud..."):
                try:
                    res = extract_paper_insights(
                        api_key=api_key,
                        model_name=model_name.strip() or DEFAULT_MODEL,
                        paper_title=str(p_rec["title"]),
                        paper_code=p_code,
                        source_text=pasted_text,
                        pdf_bytes=pdf_bytes,
                    )
                    st.session_state[state_key] = res
                    st.success("Extraction ready below. Review and approve what you want to keep.")
                except Exception as exc:
                    st.error(f"Extraction failed: {exc}")

    extraction = st.session_state.get(state_key)
    if not extraction:
        return

    st.divider()
    st.markdown("#### 🧐 Review & Approve Suggestions")

    with st.form(f"ai_approve_form_{pid}_{paper_id}"):
        save_to_paper = st.checkbox("Update `papers` (`findings` & `author_gap`)", value=True)
        rev_findings = st.text_area("Key Findings", value=extraction.get("key_findings", ""), height=110)
        rev_stated_gap = st.text_area("Author-Stated Gap", value=extraction.get("author_stated_gap", ""), height=100)

        save_to_analysis = st.checkbox("Save / update `analyses` record for this paper", value=False)
        rev_inferred_gap = st.text_area(
            "Researcher-Inferred Gap (for Analysis)",
            value=extraction.get("researcher_inferred_gap", ""),
            height=90,
        )

        st.markdown("**Candidate Evidence Claims (Check to save into `evidence`):**")
        next_code_start = int(_get_next_evidence_code(conn, pid)[1:])
        approved_claims = []

        candidates = extraction.get("candidate_evidence", [])
        if not candidates:
            st.caption("No candidate evidence claims returned.")
        else:
            for idx, item in enumerate(candidates):
                c1, c2 = st.columns([0.12, 0.88])
                keep_claim = c1.checkbox("Keep", value=True, key=f"ai_keep_ev_{pid}_{paper_id}_{idx}")
                ev_code_val = c2.text_input(
                    f"Evidence ID #{idx + 1}",
                    value=f"E{next_code_start + idx:03d}",
                    key=f"ai_ev_code_{pid}_{paper_id}_{idx}",
                )
                claim_val = st.text_area(
                    f"Claim #{idx + 1}",
                    value=item.get("claim", ""),
                    key=f"ai_ev_claim_{pid}_{paper_id}_{idx}",
                )
                ca, cb = st.columns(2)
                page_val = ca.text_input(f"Page #{idx + 1}", value=item.get("page", ""), key=f"ai_ev_page_{pid}_{paper_id}_{idx}")
                notes_val = cb.text_input(f"Notes #{idx + 1}", value=item.get("notes", ""), key=f"ai_ev_notes_{pid}_{paper_id}_{idx}")
                if keep_claim and claim_val.strip():
                    approved_claims.append({
                        "code": ev_code_val.strip(),
                        "claim": claim_val.strip(),
                        "page": page_val.strip(),
                        "notes": notes_val.strip(),
                    })

        approve_btn = st.form_submit_button("✅ Approve & Save Selected to ROS")

    if approve_btn:
        cur = conn.cursor()
        saved_parts = []

        if save_to_paper:
            cur.execute(
                "UPDATE papers SET findings=?, author_gap=? WHERE id=? AND project_id=?",
                (rev_findings.strip(), rev_stated_gap.strip(), int(paper_id), pid),
            )
            saved_parts.append("paper metadata")

        if save_to_analysis:
            cur.execute(
                """INSERT INTO analyses(project_id, paper_code, author_findings, author_gap, inferred_gap, status)
                   VALUES(?, ?, ?, ?, ?, 'In Progress')
                   ON CONFLICT(project_id, paper_code) DO UPDATE SET
                   author_findings=excluded.author_findings,
                   author_gap=excluded.author_gap,
                   inferred_gap=excluded.inferred_gap""",
                (pid, p_code, rev_findings.strip(), rev_stated_gap.strip(), rev_inferred_gap.strip()),
            )
            saved_parts.append("paper analysis")

        ev_inserted = 0
        for ev in approved_claims:
            if not ev["code"]:
                continue
            try:
                cur.execute(
                    """INSERT INTO evidence(project_id, evidence_code, paper_code, claim, source, year, page, notes)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        pid,
                        ev["code"],
                        p_code,
                        ev["claim"],
                        str(p_rec["title"]),
                        str(p_rec["year"] or ""),
                        ev["page"],
                        ev["notes"],
                    ),
                )
                ev_inserted += 1
            except IntegrityError:
                st.warning(f"Skipped duplicate Evidence ID `{ev['code']}`.")

        if ev_inserted > 0:
            saved_parts.append(f"{ev_inserted} evidence claim(s)")

        conn.commit()
        if saved_parts:
            st.success(f"Approved and saved: {', '.join(saved_parts)}.")
            st.session_state.pop(state_key, None)
            st.rerun()
        else:
            st.info("Nothing selected to save.")