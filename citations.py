import re
import sqlite3
from db_compat import IntegrityError
import pandas as pd
import streamlit as st


def parse_bibtex(text: str) -> list[dict]:
    """Parse BibTeX string into a list of standardized record dictionaries."""
    entries = []
    # Split by @entry_type{...}
    raw_entries = re.split(r'\n\s*@', '\n' + text)

    for raw in raw_entries:
        if not raw.strip():
            continue
        header_match = re.match(r'^([a-zA-Z]+)\s*\{\s*([^,]+),', raw)
        if not header_match:
            continue

        entry_type = header_match.group(1).lower()
        if entry_type in ['comment', 'preamble', 'string']:
            continue

        cite_key = header_match.group(2).strip()
        body = raw[header_match.end():]

        # Extract field key-value pairs
        fields = {}
        # Pattern to match key = {val} or key = "val" or key = val
        field_matches = re.findall(
            r'([a-zA-Z0-9_\-]+)\s*=\s*(?:\{([^}]*)\}|"([^"]*)"|([^{}",\s]+))',
            body
        )

        for key, val1, val2, val3 in field_matches:
            k = key.lower()
            val = (val1 or val2 or val3 or '').strip()
            # Clean up latex brackets/quotes if present
            val = re.sub(r'[\{\}\"\']', '', val)
            fields[k] = val

        # Clean authors format: "Last, First and Last2, First2" -> "First Last, First2 Last2"
        authors_raw = fields.get('author', fields.get('authors', ''))
        authors_clean = authors_raw.replace(' and ', '; ')

        entries.append({
            "cite_key": cite_key,
            "title": fields.get('title', 'Untitled Paper'),
            "authors": authors_clean,
            "publication": fields.get('journal', fields.get('booktitle', fields.get('publisher', ''))),
            "year": fields.get('year', ''),
            "doi": fields.get('doi', fields.get('url', '')),
            "abstract": fields.get('abstract', ''),
        })

    return entries


def parse_ris(text: str) -> list[dict]:
    """Parse RIS string into a list of standardized record dictionaries."""
    entries = []
    current = {}
    authors = []

    lines = text.splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue

        # Matching standard RIS tag lines: "TY   - JOUR"
        match = re.match(r'^([A-Z0-9]{2})\s*-\s*(.*)$', line)
        if match:
            tag, val = match.group(1), match.group(2).strip()
            if tag == 'TY':
                if current and ('title' in current or authors):
                    if authors:
                        current['authors'] = '; '.join(authors)
                    entries.append(current)
                current = {'title': '', 'authors': '', 'publication': '', 'year': '', 'doi': '', 'abstract': ''}
                authors = []
            elif tag in ['TI', 'T1']:
                current['title'] = val
            elif tag in ['AU', 'A1', 'A2']:
                authors.append(val)
            elif tag in ['JO', 'JF', 'T2', 'JA']:
                current['publication'] = val
            elif tag in ['PY', 'Y1']:
                # Extract year digits
                year_match = re.search(r'\d{4}', val)
                current['year'] = year_match.group(0) if year_match else val
            elif tag in ['DO', 'UR']:
                current['doi'] = val
            elif tag in ['AB', 'N2']:
                current['abstract'] = val
            elif tag == 'ER':
                if current and ('title' in current or authors):
                    if authors:
                        current['authors'] = '; '.join(authors)
                    entries.append(current)
                current = {}
                authors = []

    if current and ('title' in current or authors):
        if authors:
            current['authors'] = '; '.join(authors)
        entries.append(current)

    return entries


def get_next_paper_code(conn, project_id: int) -> str:
    """Auto-generate sequential Paper ID like P001, P002, P003."""
    cur = conn.cursor()
    cur.execute("SELECT paper_code FROM papers WHERE project_id=?", (project_id,))
    rows = cur.fetchall()

    max_num = 0
    for r in rows:
        code = str(r[0]).strip().upper()
        if code.startswith('P') and code[1:].isdigit():
            num = int(code[1:])
            if num > max_num:
                max_num = num

    return f"P{max_num + 1:03d}"


def render_citation_importer(conn, pid: int):
    """UI Component for importing .bib or .ris files into Literature Matrix."""
    st.markdown("### 📥 Bulk Import Papers (BibTeX / RIS)")
    st.caption("Upload bibliography files from Zotero, Mendeley, Scopus, IEEE, or Google Scholar.")

    uploaded_file = st.file_uploader(
        "Upload a .bib or .ris file",
        type=["bib", "ris", "txt"],
        key=f"citation_file_uploader_{pid}"
    )

    if uploaded_file is not None:
        content = uploaded_file.getvalue().decode("utf-8", errors="ignore")
        fname = uploaded_file.name.lower()

        if fname.endswith(".bib") or "@" in content:
            parsed_entries = parse_bibtex(content)
            fmt_detected = "BibTeX"
        else:
            parsed_entries = parse_ris(content)
            fmt_detected = "RIS"

        if not parsed_entries:
            st.warning(f"Could not parse any valid records from this {fmt_detected} file.")
            return

        st.success(f"Successfully parsed **{len(parsed_entries)}** paper entry/entries ({fmt_detected} format).")

        # Preview Dataframe with editable/assignable IDs
        preview_data = []
        cur_num_start = int(get_next_paper_code(conn, pid).replace('P', ''))

        for idx, entry in enumerate(parsed_entries):
            preview_data.append({
                "Import": True,
                "Assigned Paper ID": f"P{cur_num_start + idx:03d}",
                "Title": entry["title"],
                "Authors": entry["authors"],
                "Journal / Pub": entry["publication"],
                "Year": entry["year"],
                "DOI / URL": entry["doi"],
            })

        df_preview = pd.DataFrame(preview_data)

        st.markdown("#### Review & Confirm Import")
        st.caption("Uncheck any papers you wish to skip before saving to your matrix.")

        edited_df = st.data_editor(
            df_preview,
            column_config={
                "Import": st.column_config.CheckboxColumn("Import?", default=True),
                "Assigned Paper ID": st.column_config.TextColumn("Paper ID", required=True),
            },
            hide_index=True,
            use_container_width=True,
            key=f"citation_editor_{pid}"
        )

        with st.form(f"citation_import_confirm_form_{pid}"):
            imp_status = st.selectbox("Assign Reading Status", ["To Read", "Reading", "Analysed", "Included"])
            imp_theme = st.text_input("Assign Theme (Optional)", placeholder="e.g. AI Ethics / LLM Governance")
            save_import_btn = st.form_submit_button("Import Selected Papers into Literature Matrix")

        if save_import_btn:
            selected_rows = edited_df[edited_df["Import"] == True]
            if selected_rows.empty:
                st.warning("No papers selected for import.")
                return

            cur = conn.cursor()
            inserted_count = 0
            skipped_count = 0

            for _, row in selected_rows.iterrows():
                p_code = str(row["Assigned Paper ID"]).strip()
                p_title = str(row["Title"]).strip()
                p_authors = str(row["Authors"]).strip()
                p_pub = str(row["Journal / Pub"]).strip()
                p_year = str(row["Year"]).strip()

                try:
                    cur.execute(
                        """INSERT INTO papers(project_id, paper_code, title, authors, publication, year, theme, status)
                           VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                        (pid, p_code, p_title, p_authors, p_pub, p_year, imp_theme.strip(), imp_status)
                    )
                    inserted_count += 1
                except IntegrityError:
                    skipped_count += 1

            conn.commit()
            if inserted_count > 0:
                st.success(f"Imported **{inserted_count}** paper(s) into your Literature Matrix!")
            if skipped_count > 0:
                st.warning(f"Skipped **{skipped_count}** paper(s) due to duplicate Paper ID conflict.")
            st.rerun()