import sqlite3
from db_compat import IntegrityError, read_df
import pandas as pd
import streamlit as st
from pathlib import Path


def init_manuscript_tables(conn):
    """Ensure manuscript and chapter tables exist in ros.db."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS chapters(
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL,
        chapter_code TEXT NOT NULL,
        title TEXT NOT NULL,
        target_words INTEGER DEFAULT 1000,
        content TEXT DEFAULT '',
        status TEXT DEFAULT 'Draft',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(project_id, chapter_code),
        FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    """)


def get_next_chapter_code(conn, project_id: int) -> str:
    """Auto-generate chapter code like CH01, CH02."""
    cur = conn.cursor()
    cur.execute("SELECT chapter_code FROM chapters WHERE project_id=?", (project_id,))
    rows = cur.fetchall()

    max_num = 0
    for r in rows:
        code = str(r[0]).strip().upper()
        if code.startswith('CH') and code[2:].isdigit():
            num = int(code[2:])
            if num > max_num:
                max_num = num

    return f"CH{max_num + 1:02d}"


def build_chapter_docx(title: str, content: str, references: list[dict]):
    """Generate Word (.docx) file for a chapter including cited references."""
    import io
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.add_heading(title, level=0)

    # Content paragraphs
    paragraphs = content.split('\n\n')
    for p in paragraphs:
        if p.strip():
            doc.add_paragraph(p.strip())

    # References section
    if references:
        doc.add_heading("References", level=1)
        for ref in references:
            p = doc.add_paragraph(style="List Bullet")
            ref_str = f"{ref['authors']} ({ref['year']}). {ref['title']}."
            if ref['publication']:
                ref_str += f" {ref['publication']}."
            p.add_run(ref_str)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_manuscript_workspace(conn, pid: int, current_user: str):
    """Main UI for Chapter Drafting Workspace."""
    init_manuscript_tables(conn)

    st.markdown("### ✍️ Manuscript & Chapter Drafting Workspace")
    st.caption("Draft thesis sections side-by-side with your linked Evidence, Papers, and Gaps.")

    # Fetch chapters
    ch_df = read_df(
        conn,
        "SELECT * FROM chapters WHERE project_id=? ORDER BY chapter_code",
        params=(pid,)
    )

    tab_editor, tab_create, tab_manage = st.tabs([
        "📝 Split-Screen Writer",
        "➕ Create Chapter",
        "⚙️ Manage Chapters"
    ])

    with tab_create:
        st.markdown("#### Create New Chapter or Section")
        with st.form(f"create_chapter_form_{pid}", clear_on_submit=True):
            suggested_code = get_next_chapter_code(conn, pid)
            c1, c2 = st.columns([1, 3])
            code = c1.text_input("Chapter Code", value=suggested_code)
            title = c2.text_input("Chapter Title", placeholder="e.g. Chapter 2: Literature Review on Platform Governance")
            target_w = st.number_input("Target Word Count", min_value=100, max_value=50000, value=2500, step=500)
            status = st.selectbox("Status", ["Outline", "Draft", "In Review", "Complete"])
            submit = st.form_submit_button("Create Chapter")

        if submit:
            if not code.strip() or not title.strip():
                st.error("Chapter code and title are required.")
            else:
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "INSERT INTO chapters(project_id, chapter_code, title, target_words, content, status) VALUES(?,?,?,?,?,?)",
                        (pid, code.strip(), title.strip(), target_w, "", status)
                    )
                    conn.commit()
                    st.success(f"Created {code.strip()} — {title.strip()}")
                    st.rerun()
                except IntegrityError:
                    st.error("That Chapter Code already exists in this project.")

    with tab_manage:
        if ch_df.empty:
            st.info("No chapters created yet.")
        else:
            st.markdown("#### Existing Chapters")
            st.dataframe(
                ch_df[["chapter_code", "title", "target_words", "status", "updated_at"]].rename(
                    columns={
                        "chapter_code": "Code",
                        "title": "Title",
                        "target_words": "Target Words",
                        "status": "Status",
                        "updated_at": "Last Updated"
                    }
                ),
                use_container_width=True,
                hide_index=True
            )

    with tab_editor:
        if ch_df.empty:
            st.info("Create a chapter in the '➕ Create Chapter' tab to start writing.")
            return

        ch_map = {f"{r.chapter_code} — {r.title}": int(r.id) for r in ch_df.itertuples()}
        selected_ch_label = st.selectbox("Select Chapter to Edit", list(ch_map.keys()), key=f"ms_ch_select_{pid}")
        ch_id = ch_map[selected_ch_label]
        ch_rec = ch_df[ch_df["id"] == ch_id].iloc[0]

        # Fetch research context for side-by-side reference picker
        papers_df = read_df(conn, "SELECT paper_code, title, authors, year FROM papers WHERE project_id=? ORDER BY paper_code", params=(pid,))
        evidence_df = read_df(conn, "SELECT evidence_code, paper_code, claim, page FROM evidence WHERE project_id=? ORDER BY evidence_code", params=(pid,))
        gaps_df = read_df(conn, "SELECT gap_code, statement FROM gaps WHERE project_id=? ORDER BY gap_code", params=(pid,))

        col_editor, col_picker = st.columns([1.4, 1], gap="large")

        with col_picker:
            st.markdown("#### 🔍 Evidence & Citation Helper")
            picker_type = st.radio("Browse Context", ["Papers", "Evidence", "Gaps"], horizontal=True, key=f"ms_picker_type_{pid}")

            if picker_type == "Papers":
                if papers_df.empty:
                    st.caption("No papers available in Literature Matrix.")
                else:
                    st.caption("Click to copy citation codes for your text:")
                    for p in papers_df.itertuples():
                        auth_short = (p.authors or "").split(";")[0].split(",")[0]
                        cite_str = f"({auth_short}, {p.year or 'n.d.'})" if auth_short else f"({p.paper_code})"
                        with st.expander(f"**{p.paper_code}** · {cite_str} — {p.title[:40]}..."):
                            st.write(f"**Authors:** {p.authors}")
                            st.write(f"**Year:** {p.year}")
                            st.code(f"[{p.paper_code}]", language="text")

            elif picker_type == "Evidence":
                if evidence_df.empty:
                    st.caption("No evidence logged in Evidence Repository.")
                else:
                    st.caption("Inline claims & page references:")
                    for ev in evidence_df.itertuples():
                        pg_str = f" (p. {ev.page})" if ev.page else ""
                        with st.expander(f"**{ev.evidence_code}** ({ev.paper_code or 'Unlinked'}){pg_str}"):
                            st.write(f'"{ev.claim}"')
                            st.code(f"[{ev.evidence_code}]", language="text")

            elif picker_type == "Gaps":
                if gaps_df.empty:
                    st.caption("No gaps created in Research Gaps.")
                else:
                    for g in gaps_df.itertuples():
                        with st.expander(f"**{g.gap_code}** — {g.statement[:40]}..."):
                            st.write(g.statement)
                            st.code(f"[{g.gap_code}]", language="text")

        with col_editor:
            st.markdown(f"#### 📝 Writing `{ch_rec['chapter_code']}`: {ch_rec['title']}")

            current_content = ch_rec["content"] or ""
            words_written = len(current_content.split())
            target_words = int(ch_rec["target_words"] or 1000)
            progress = min(1.0, words_written / max(1, target_words))

            m1, m2 = st.columns(2)
            m1.metric("Word Count", f"{words_written} / {target_words} words")
            m2.progress(progress, text=f"{int(progress * 100)}% of target")

            with st.form(f"manuscript_draft_form_{ch_id}"):
                new_title = st.text_input("Title", value=str(ch_rec["title"]))
                new_status = st.selectbox(
                    "Chapter Status",
                    ["Outline", "Draft", "In Review", "Complete"],
                    index=["Outline", "Draft", "In Review", "Complete"].index(ch_rec["status"]) if ch_rec["status"] in ["Outline", "Draft", "In Review", "Complete"] else 1
                )
                new_content = st.text_area(
                    "Draft Content (Markdown supported)",
                    value=current_content,
                    height=450,
                    key=f"ch_text_area_{ch_id}"
                )
                save_btn = st.form_submit_button("💾 Save Draft")

            if save_btn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE chapters SET title=?, content=?, status=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND project_id=?",
                    (new_title.strip(), new_content, new_status, int(ch_id), pid)
                )
                conn.commit()
                st.success("Draft saved successfully!")
                st.rerun()

            # Export section
            st.divider()
            st.markdown("#### 📄 Export Chapter")

            # Collect references cited in this chapter content (e.g., [P001], [P002])
            cited_papers = []
            if not papers_df.empty:
                for p in papers_df.itertuples():
                    if f"[{p.paper_code}]" in new_content or p.paper_code in new_content:
                        cited_papers.append({
                            "code": p.paper_code,
                            "title": p.title,
                            "authors": p.authors,
                            "year": p.year,
                            "publication": ""
                        })

            try:
                docx_bytes = build_chapter_docx(new_title, new_content, cited_papers)
                st.download_button(
                    "📥 Export Chapter to Word (.docx)",
                    data=docx_bytes,
                    file_name=f"ROS_{ch_rec['chapter_code']}_{new_title.replace(' ', '_')}.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    key=f"dl_docx_ch_{ch_id}"
                )
            except ImportError:
                st.info("Install `python-docx` to enable Word export.")