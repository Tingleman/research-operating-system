import base64
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from citations import render_citation_importer
from manuscript import render_manuscript_workspace
from ai_extractor import render_ai_extractor_tab
from streamlit_pdf_viewer import pdf_viewer

from db_compat import cloud_enabled, connect as cloud_connect, IntegrityError, read_df
from cloud_storage import upload_pdf, cache_papers

from auth import (
    is_admin,
    render_admin_registry,
    render_auth_gate,
    render_sidebar_account_controls,
    verify_user_password,
)

ROOT = Path(__file__).parent
DB = ROOT / "data" / "ros.db"
DB.parent.mkdir(parents=True, exist_ok=True)

st.set_page_config(page_title="ROS", page_icon="📚", layout="wide")


def conn():
    if cloud_enabled():
        return cloud_connect()
    c = sqlite3.connect(DB)
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    # Cloud schema/data are provisioned in Supabase; never run SQLite DDL against PostgreSQL.
    if cloud_enabled():
        with conn() as c:
            c.execute("SELECT 1 FROM public.projects LIMIT 1")
        return
    # Create the original tables if this is a new database. Existing tables/data remain intact.
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS projects(
            id INTEGER PRIMARY KEY,
            project_code TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            research_type TEXT DEFAULT '',
            research_question TEXT DEFAULT '',
            phase TEXT DEFAULT 'Planning',
            status TEXT DEFAULT 'Planning'
        );
        CREATE TABLE IF NOT EXISTS papers(
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            paper_code TEXT NOT NULL,
            title TEXT NOT NULL,
            authors TEXT DEFAULT '',
            publication TEXT DEFAULT '',
            year TEXT DEFAULT '',
            theme TEXT DEFAULT '',
            theory TEXT DEFAULT '',
            methodology TEXT DEFAULT '',
            findings TEXT DEFAULT '',
            author_gap TEXT DEFAULT '',
            relevance TEXT DEFAULT '',
            status TEXT DEFAULT 'To Read',
            UNIQUE(project_id,paper_code),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS evidence(
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            evidence_code TEXT NOT NULL,
            paper_code TEXT DEFAULT '',
            claim TEXT NOT NULL,
            source TEXT DEFAULT '',
            year TEXT DEFAULT '',
            url TEXT DEFAULT '',
            page TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            UNIQUE(project_id,evidence_code),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS analyses(
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            paper_code TEXT NOT NULL,
            author_findings TEXT DEFAULT '',
            author_gap TEXT DEFAULT '',
            inferred_gap TEXT DEFAULT '',
            reflection TEXT DEFAULT '',
            contribution TEXT DEFAULT '',
            status TEXT DEFAULT 'In Progress',
            UNIQUE(project_id,paper_code),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS gaps(
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            gap_code TEXT NOT NULL,
            statement TEXT NOT NULL,
            origin TEXT DEFAULT 'Researcher-inferred',
            rationale TEXT DEFAULT '',
            status TEXT DEFAULT 'Under Review',
            UNIQUE(project_id,gap_code),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            question_code TEXT NOT NULL,
            question TEXT NOT NULL,
            kind TEXT DEFAULT 'Sub-question',
            status TEXT DEFAULT 'Draft',
            UNIQUE(project_id,question_code),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS question_gaps(
            question_id INTEGER NOT NULL,
            gap_id INTEGER NOT NULL,
            PRIMARY KEY(question_id,gap_id),
            FOREIGN KEY(question_id) REFERENCES questions(id) ON DELETE CASCADE,
            FOREIGN KEY(gap_id) REFERENCES gaps(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS gap_papers(
            gap_id INTEGER NOT NULL,
            paper_id INTEGER NOT NULL,
            relationship_note TEXT DEFAULT '',
            PRIMARY KEY(gap_id,paper_id),
            FOREIGN KEY(gap_id) REFERENCES gaps(id) ON DELETE CASCADE,
            FOREIGN KEY(paper_id) REFERENCES papers(id) ON DELETE CASCADE
        );
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS app_settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            email TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS password_reset_otps(
            username TEXT PRIMARY KEY,
            otp_hash TEXT NOT NULL,
            expires_at REAL NOT NULL
        );
        """)
        user_cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
        if "email" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN email TEXT DEFAULT ''")

        proj_cols = [r[1] for r in c.execute("PRAGMA table_info(projects)").fetchall()]
        if "is_deleted" not in proj_cols:
            c.execute("ALTER TABLE projects ADD COLUMN is_deleted INTEGER DEFAULT 0")
        if "owner_username" not in proj_cols:
            c.execute("ALTER TABLE projects ADD COLUMN owner_username TEXT DEFAULT ''")
        first_user = c.execute("SELECT username FROM users ORDER BY id ASC LIMIT 1").fetchone()
        if first_user:
            c.execute(
                "UPDATE projects SET owner_username=? WHERE owner_username IS NULL OR TRIM(owner_username)=''",
                (first_user[0],),
            )


def q(sql, args=()):
    with conn() as c:
        return read_df(c, sql, params=args)


def run(sql, args=()):
    with conn() as c:
        c.execute(sql, args)


def run_many(sql, rows):
    with conn() as c:
        c.executemany(sql, rows)


def options_for(df, code_col, label_col=None):
    if df.empty:
        return {}
    if label_col and label_col in df.columns:
        return {f"{r[code_col]} — {r[label_col]}": r[code_col] for _, r in df.iterrows()}
    return {str(v): v for v in df[code_col].tolist()}


def set_links(table, left_col, left_id, right_col, right_ids, extra_col=None, extra_value=""):
    # Replace only the selected record's links; other records are untouched.
    with conn() as c:
        c.execute(f"DELETE FROM {table} WHERE {left_col}=?", (left_id,))
        if extra_col:
            c.executemany(
                f"INSERT INTO {table}({left_col},{right_col},{extra_col}) VALUES(?,?,?)",
                [(left_id, rid, extra_value) for rid in right_ids],
            )
        else:
            c.executemany(
                f"INSERT INTO {table}({left_col},{right_col}) VALUES(?,?)",
                [(left_id, rid) for rid in right_ids],
            )


def get_setting(key: str):
    df = q("SELECT value FROM app_settings WHERE key=?", (key,))
    return str(df.iloc[0]["value"]) if not df.empty else None


def set_setting(key: str, value: str):
    run(
        "INSERT INTO app_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


init()

# --- GLOBAL UI/UX REDESIGN (PHASE 2) ---
st.markdown("""
<style>
/* Main Workspace Background */
.stApp {
    background-color: #080d14;
    color: #edf3f8;
}
/* Dark Professional Sidebar */
[data-testid="stSidebar"] {
    background-color: #05080c !important;
    border-right: 1px solid #1f2b39 !important;
}
/* Sidebar Navigation Text */
[data-testid="stSidebar"] * {
    color: #9aaabd !important;
}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p {
    font-weight: 600;
    letter-spacing: 0.05em;
}
/* Top Header */
[data-testid="stHeader"] {
    background-color: rgba(8, 13, 20, 0.8) !important;
}
/* Typography & Headings */
h1, h2, h3, h4, h5, h6 {
    color: #edf3f8 !important;
    font-weight: 760 !important;
    letter-spacing: -0.02em !important;
}
p, span, div, label {
    color: #c5d3e8;
}
/* Standard Metric Cards */
div[data-testid="stMetric"] {
    background: linear-gradient(145deg, #101925, #0c131d);
    border: 1px solid #263342;
    padding: 0.8rem 1.2rem;
    border-radius: 12px;
    box-shadow: 0 4px 6px rgba(0,0,0,0.1);
}
div[data-testid="stMetric"] label {
    color: #8ea1b5 !important;
    font-weight: 700 !important;
    letter-spacing: 0.05em;
    text-transform: uppercase;
}
div[data-testid="stMetric"] div {
    color: #edf3f8 !important;
}
/* Form Inputs & Selectboxes */
.stTextInput>div>div>input, .stTextArea>div>div>textarea, .stSelectbox>div>div>div {
    background-color: #101925 !important;
    color: #edf3f8 !important;
    border: 1px solid #263342 !important;
    border-radius: 6px !important;
}
/* Tabs */
.stTabs [data-baseweb="tab-list"] {
    background-color: transparent;
    border-bottom: 2px solid #1f2b39;
}
.stTabs [data-baseweb="tab"] {
    color: #9aaabd;
}
.stTabs [aria-selected="true"] {
    color: #83dce4 !important;
    border-bottom: 2px solid #83dce4 !important;
}
/* Streamlit Dataframes */
[data-testid="stDataFrame"] {
    background-color: #101925;
    border-radius: 8px;
    border: 1px solid #263342;
    padding: 0.5rem;
}
</style>
""", unsafe_allow_html=True)

# Polished Header Replacement
st.markdown('<div style="font-size: 2.2rem; font-weight: 800; color: #edf3f8; margin-bottom: 0;">📚 ROS — Research Operations System</div>', unsafe_allow_html=True)
st.markdown('<div style="color: #83dce4; font-size: 0.85rem; font-weight: 600; letter-spacing: 0.1em; text-transform: uppercase; margin-bottom: 2rem;">Institutional Research Workspace</div>', unsafe_allow_html=True)

# --- PHASE 4: USER AUTHENTICATION GATE (delegated to auth.py) ---
current_user = render_auth_gate()

projects = q(
    "SELECT * FROM projects WHERE COALESCE(is_deleted, 0)=0 AND owner_username=? ORDER BY project_code",
    (current_user,),
)

with st.sidebar:
    nav_pages = [
        "Dashboard",
        "Projects",
        "Literature Matrix",
        "Evidence Repository",
        "Paper Analysis",
        "Research Gaps",
        "Research Questions",
        "Traceability",
        "Living Research Field",
        "Manuscript Workspace",
        "Export / Backup",
    ]
    if is_admin(current_user):
        nav_pages.append("🛡️ Admin Registry")

    page = st.radio("Navigate", nav_pages)

    if not projects.empty:
        project_options = {
            f"{r.project_code} — {r.title}": int(r.id)
            for r in projects.itertuples()
        }
        selected_project = st.selectbox("Active project", list(project_options))
        pid = project_options[selected_project]
    else:
        pid = None

    render_sidebar_account_controls(current_user)


def need_project():
    if pid is None:
        st.warning("Create a project first in Projects.")
        return False
    return True


if page == "Dashboard":
    if pid is None:
        st.info("Select or create a project to begin.")
    else:
        p = q("SELECT * FROM projects WHERE id=?", (pid,)).iloc[0]

        st.markdown("""
        <style>
        .dash-card {
            background: linear-gradient(145deg, #101925, #0c131d);
            border: 1px solid #263342;
            border-radius: 12px;
            padding: 1.5rem;
            margin-bottom: 1rem;
        }
        .dash-metric-title {
            color: #8ea1b5;
            text-transform: uppercase;
            letter-spacing: 0.1em;
            font-size: 0.75rem;
            font-weight: 700;
            margin-bottom: 0.5rem;
        }
        .dash-metric-value {
            color: #edf3f8;
            font-size: 2.2rem;
            font-weight: 700;
            line-height: 1;
        }
        .dash-title {
            font-size: 1.8rem;
            font-weight: 700;
            color: #edf3f8;
            margin-bottom: 0.5rem;
            line-height: 1.2;
        }
        .dash-subtitle {
            color: #83dce4;
            font-weight: 700;
            font-size: 0.85rem;
            letter-spacing: 0.15em;
            text-transform: uppercase;
            margin-bottom: 0.2rem;
        }
        </style>
        """, unsafe_allow_html=True)

        st.markdown(f'<div class="dash-subtitle">Workspace: {p["project_code"]}</div>', unsafe_allow_html=True)
        st.markdown(f'<div class="dash-title">{p["title"]}</div>', unsafe_allow_html=True)
        st.write(f"**Phase:** {p['phase']}   |   **Status:** {p['status']}   |   **Type:** {p['research_type']}")
        st.divider()

        st.markdown("### Research Inventory")
        c1, c2, c3, c4 = st.columns(4)
        num_papers = int(q("SELECT COUNT(*) AS n FROM papers WHERE project_id=?", (pid,)).iloc[0]["n"])
        num_evidence = int(q("SELECT COUNT(*) AS n FROM evidence WHERE project_id=?", (pid,)).iloc[0]["n"])
        num_gaps = int(q("SELECT COUNT(*) AS n FROM gaps WHERE project_id=?", (pid,)).iloc[0]["n"])
        num_questions = int(q("SELECT COUNT(*) AS n FROM questions WHERE project_id=?", (pid,)).iloc[0]["n"])

        c1.metric("Papers", num_papers)
        c2.metric("Evidence", num_evidence)
        c3.metric("Research Gaps", num_gaps)
        c4.metric("Questions", num_questions)

        st.divider()

        st.markdown("### Traceability Health")
        q_no_gaps = int(q("SELECT COUNT(*) AS n FROM questions q LEFT JOIN question_gaps qg ON qg.question_id=q.id WHERE q.project_id=? AND qg.question_id IS NULL", (pid,)).iloc[0]["n"])
        g_no_papers = int(q("SELECT COUNT(*) AS n FROM gaps g LEFT JOIN gap_papers gp ON gp.gap_id=g.id WHERE g.project_id=? AND gp.gap_id IS NULL", (pid,)).iloc[0]["n"])
        p_no_evidence = int(q("SELECT COUNT(*) AS n FROM papers p LEFT JOIN evidence e ON e.project_id=p.project_id AND e.paper_code=p.paper_code WHERE p.project_id=? AND e.id IS NULL", (pid,)).iloc[0]["n"])

        hc1, hc2, hc3 = st.columns(3)
        with hc1:
            st.markdown(f"""
            <div class="dash-card">
                <div class="dash-metric-title">Questions Missing Gaps</div>
                <div class="dash-metric-value" style="color: {'#ff6b6b' if q_no_gaps > 0 else '#85c9a8'}">{q_no_gaps}</div>
            </div>
            """, unsafe_allow_html=True)
        with hc2:
            st.markdown(f"""
            <div class="dash-card">
                <div class="dash-metric-title">Gaps Missing Papers</div>
                <div class="dash-metric-value" style="color: {'#ff6b6b' if g_no_papers > 0 else '#85c9a8'}">{g_no_papers}</div>
            </div>
            """, unsafe_allow_html=True)
        with hc3:
            st.markdown(f"""
            <div class="dash-card">
                <div class="dash-metric-title">Papers Missing Evidence</div>
                <div class="dash-metric-value" style="color: {'#e9bd7c' if p_no_evidence > 0 else '#85c9a8'}">{p_no_evidence}</div>
            </div>
            """, unsafe_allow_html=True)

        if q_no_gaps == 0 and g_no_papers == 0 and p_no_evidence == 0 and num_papers > 0:
            st.success("Excellent! All current research records are fully traceable across the workflow.")
        elif num_papers > 0:
            st.info("Navigate to the Traceability module to connect orphaned records and secure your evidence chain.")

        st.divider()

        st.markdown("### Reading Progress")
        status_df = q("SELECT status, COUNT(*) as count FROM papers WHERE project_id=? GROUP BY status ORDER BY count DESC", (pid,))
        if not status_df.empty:
            st.dataframe(
                status_df.rename(columns={"status": "Reading Status", "count": "Number of Papers"}),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.caption("No papers added to the matrix yet.")


elif page == "Projects":
    st.subheader("Projects")
    tab_create, tab_manage = st.tabs(["Create & View Projects", "Delete & Restore (Vault Passkey Protected)"])

    with tab_create:
        st.markdown("Create a new project in your personal workspace.")
        with st.form("project_create"):
            code = st.text_input("Project code", placeholder="e.g., ROS-002")
            title = st.text_input("Title", placeholder="Enter your research project title")
            typ = st.selectbox("Research type", ["Qualitative case study", "Quantitative study", "Mixed methods", "Literature review", "Other"])
            rq = st.text_area("Main research question")
            phase = st.selectbox("Current phase", ["Planning", "Research Design", "Literature Review", "Data Collection", "Analysis", "Writing", "Completed"])
            status = st.selectbox("Status", ["Planning", "Active", "On Hold", "Completed"])
            submitted = st.form_submit_button("Create project")
        if submitted:
            if not code.strip() or not title.strip():
                st.error("Project code and title are required.")
            else:
                try:
                    run(
                        "INSERT INTO projects(project_code,title,research_type,research_question,phase,status,is_deleted,owner_username) VALUES(?,?,?,?,?,?,0,?)",
                        (code.strip(), title.strip(), typ, rq, phase, status, current_user),
                    )
                    st.success("Project created.")
                    st.rerun()
                except IntegrityError:
                    st.error("That project code is already in use. Please choose a unique project code.")

        st.subheader("Active Projects")
        st.dataframe(
            q(
                """SELECT project_code AS 'Project code', title AS Title, research_type AS 'Research type',
                          phase AS Phase, status AS Status
                   FROM projects WHERE COALESCE(is_deleted, 0)=0 AND owner_username=? ORDER BY project_code""",
                (current_user,),
            ),
            use_container_width=True,
            hide_index=True,
        )

    with tab_manage:
        st.caption("All project deletions and restores are protected by your account's **Vault Passkey** (update it anytime in the sidebar).")

        # 1. Soft-Delete (Move Active Project to Trash)
        st.markdown("### 🗑️ Delete Project (Move to Trash)")
        st.caption("Deleted projects are hidden from your workspace, but all their papers, evidence, gaps, and questions remain safely restorable with your Vault Passkey.")
        active_projs = q(
            "SELECT id, project_code, title FROM projects WHERE COALESCE(is_deleted, 0)=0 AND owner_username=? ORDER BY project_code",
            (current_user,),
        )
        if active_projs.empty:
            st.info("No active projects available.")
        else:
            del_map = {f"{r.project_code} — {r.title}": int(r.id) for r in active_projs.itertuples()}
            del_choice = st.selectbox("Select an active project to delete", list(del_map), key="proj_soft_del_choice")
            del_id = del_map[del_choice]
            with st.form(f"soft_del_proj_form_{del_id}"):
                confirm_proj_del = st.checkbox(f"I confirm I want to move '{del_choice}' to Trash")
                del_pw = st.text_input("Enter your Vault Passkey", type="password")
                do_soft_del = st.form_submit_button("Delete Project (Move to Trash)")
            if do_soft_del:
                if not confirm_proj_del:
                    st.error("Please check the confirmation box first.")
                elif not verify_user_password(current_user, del_pw):
                    st.error("Incorrect Vault Passkey. Project was not deleted.")
                else:
                    run("UPDATE projects SET is_deleted=1 WHERE id=? AND owner_username=?", (del_id, current_user))
                    st.success("Project moved to Trash. You can restore it below using your Vault Passkey.")
                    st.rerun()

        st.divider()

        # 2. Restore Deleted Project (Vault Passkey Protected)
        st.markdown("### ♻️ Restore Deleted Project")
        deleted_projs = q(
            "SELECT id, project_code, title FROM projects WHERE COALESCE(is_deleted, 0)=1 AND owner_username=? ORDER BY project_code",
            (current_user,),
        )
        if deleted_projs.empty:
            st.caption("Trash is empty. No deleted projects.")
        else:
            rest_map = {f"{r.project_code} — {r.title}": int(r.id) for r in deleted_projs.itertuples()}
            rest_choice = st.selectbox("Select a deleted project to restore", list(rest_map), key="proj_restore_choice")
            rest_id = rest_map[rest_choice]
            with st.form(f"restore_proj_form_{rest_id}"):
                entered_pw = st.text_input("Enter your Vault Passkey to restore", type="password")
                do_restore = st.form_submit_button("Restore Project")
            if do_restore:
                if not verify_user_password(current_user, entered_pw):
                    st.error("Incorrect Vault Passkey. Project was not restored.")
                else:
                    run("UPDATE projects SET is_deleted=0 WHERE id=? AND owner_username=?", (rest_id, current_user))
                    st.success(f"Restored '{rest_choice}' with all its records intact.")
                    st.rerun()


elif page == "Literature Matrix":
    st.subheader("Literature Matrix")
    if need_project():
        papers_df = q("SELECT * FROM papers WHERE project_id=? ORDER BY paper_code", (pid,))
        tab_add, tab_edit, tab_import = st.tabs(["Add paper", "Edit existing paper", "📥 Import Citation (BibTeX / RIS)"])
        with tab_add:
            with st.form("paper_add", clear_on_submit=True):
                a, b = st.columns(2)
                code = a.text_input("Paper ID", placeholder="P007")
                title = b.text_input("Title")
                authors = a.text_input("Authors")
                publication = b.text_input("Journal / Conference")
                year = a.text_input("Year")
                theme = b.text_input("Theme")
                theory = a.text_input("Primary theory")
                method = b.text_input("Methodology")
                findings = st.text_area("Key findings")
                gap = st.text_area("Author-stated research gap")
                relevance = st.text_area("Relevance to thesis")
                status = st.selectbox("Reading status", ["To Read", "Reading", "Analysed", "Included", "Excluded"])
                submit = st.form_submit_button("Save new paper")
            if submit:
                if not code.strip() or not title.strip():
                    st.error("Paper ID and title are required.")
                else:
                    try:
                        run(
                            """INSERT INTO papers(project_id,paper_code,title,authors,publication,year,theme,theory,methodology,findings,author_gap,relevance,status)
                                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (pid, code.strip(), title.strip(), authors, publication, year, theme, theory, method, findings, gap, relevance, status),
                        )
                        st.success(f"Saved {code.strip()}.")
                        st.rerun()
                    except IntegrityError:
                        st.error("That Paper ID already exists in this project. Use Edit existing paper to update it.")

        with tab_edit:
            papers_df = q("SELECT * FROM papers WHERE project_id=? ORDER BY paper_code", (pid,))
            if papers_df.empty:
                st.info("No papers to edit yet.")
            else:
                paper_map = {f"{r.paper_code} — {r.title}": int(r.id) for r in papers_df.itertuples()}
                choice = st.selectbox("Choose a paper to edit", list(paper_map), key="paper_edit_choice")
                rec = papers_df[papers_df["id"] == paper_map[choice]].iloc[0]
                with st.form("paper_edit_form"):
                    a, b = st.columns(2)
                    new_code = a.text_input("Paper ID", str(rec["paper_code"]))
                    new_title = b.text_input("Title", str(rec["title"]))
                    new_authors = a.text_input("Authors", str(rec["authors"] or ""))
                    new_publication = b.text_input("Journal / Conference", str(rec["publication"] or ""))
                    new_year = a.text_input("Year", str(rec["year"] or ""))
                    new_theme = b.text_input("Theme", str(rec["theme"] or ""))
                    new_theory = a.text_input("Primary theory", str(rec["theory"] or ""))
                    new_method = b.text_input("Methodology", str(rec["methodology"] or ""))
                    new_findings = st.text_area("Key findings", str(rec["findings"] or ""))
                    new_gap = st.text_area("Author-stated research gap", str(rec["author_gap"] or ""))
                    new_relevance = st.text_area("Relevance to thesis", str(rec["relevance"] or ""))
                    status_options = ["To Read", "Reading", "Analysed", "Included", "Excluded"]
                    status_index = status_options.index(rec["status"]) if rec["status"] in status_options else 0
                    new_status = st.selectbox("Reading status", status_options, index=status_index)
                    update_paper = st.form_submit_button("Update paper")
                if update_paper:
                    if not new_code.strip() or not new_title.strip():
                        st.error("Paper ID and title are required.")
                    else:
                        try:
                            run(
                                """UPDATE papers SET paper_code=?,title=?,authors=?,publication=?,year=?,theme=?,theory=?,methodology=?,findings=?,author_gap=?,relevance=?,status=?
                                    WHERE id=? AND project_id=?""",
                                (new_code.strip(), new_title.strip(), new_authors, new_publication, new_year, new_theme, new_theory, new_method, new_findings, new_gap, new_relevance, new_status, int(rec["id"]), pid),
                            )
                            if new_code.strip() != rec["paper_code"]:
                                run("UPDATE evidence SET paper_code=? WHERE project_id=? AND paper_code=?", (new_code.strip(), pid, rec["paper_code"]))
                                run("UPDATE analyses SET paper_code=? WHERE project_id=? AND paper_code=?", (new_code.strip(), pid, rec["paper_code"]))
                            st.success("Paper updated.")
                            st.rerun()
                        except IntegrityError:
                            st.error("That Paper ID is already used by another paper in this project.")

                with st.expander(f"🗑️ Danger Zone: Delete {rec['paper_code']}", expanded=False):
                    ev_count = int(q("SELECT COUNT(*) AS n FROM evidence WHERE project_id=? AND paper_code=?", (pid, rec["paper_code"])).iloc[0]["n"])
                    gap_count = int(q("SELECT COUNT(*) AS n FROM gap_papers WHERE paper_id=?", (int(rec["id"]),)).iloc[0]["n"])
                    st.warning(
                        f"Deleting **{rec['paper_code']}** will permanently remove this paper and its **{gap_count}** gap link(s). "
                        f"({ev_count} linked evidence record(s) will remain in Evidence Repository.)"
                    )
                    confirm_del_paper = st.checkbox(
                        f"I confirm I want to permanently delete paper {rec['paper_code']}",
                        key=f"confirm_del_paper_{pid}_{int(rec['id'])}",
                    )
                    del_paper_pw = st.text_input(
                        "Enter your Vault Passkey to confirm",
                        type="password",
                        key=f"pw_del_paper_{pid}_{int(rec['id'])}",
                    )
                    if st.button(
                        f"Delete {rec['paper_code']}",
                        disabled=not confirm_del_paper,
                        key=f"btn_del_paper_{pid}_{int(rec['id'])}",
                    ):
                        if not verify_user_password(current_user, del_paper_pw):
                            st.error("Incorrect Vault Passkey. Paper was not deleted.")
                        else:
                            run("DELETE FROM papers WHERE id=? AND project_id=?", (int(rec["id"]), pid))
                            st.success(f"Deleted paper {rec['paper_code']}.")
                            st.rerun()

        with tab_import:
            with conn() as c:
                render_citation_importer(c, pid)

        st.subheader("Current papers")
        papers_view = q(
            """SELECT id, paper_code AS 'Paper ID', title AS Title,
                      authors AS Authors, publication AS Publication,
                      year AS Year, theme AS Theme, status AS Status
                FROM papers
                WHERE project_id=?
                ORDER BY paper_code""",
            (pid,),
        )

        if papers_view.empty:
            st.info("No papers added yet.")
        else:
            sf1, sf2, sf3 = st.columns([2, 1, 1])
            paper_search = sf1.text_input(
                "Search papers",
                placeholder="Filter by ID, title, author, journal, year, or theme...",
                key=f"lm_search_{pid}",
            ).strip().lower()

            status_opts = ["All statuses"] + sorted(
                {str(s).strip() for s in papers_view["Status"].dropna() if str(s).strip()}
            )
            status_filter = sf2.selectbox("Status", status_opts, key=f"lm_status_{pid}")

            theme_opts = ["All themes"] + sorted(
                {str(t).strip() for t in papers_view["Theme"].dropna() if str(t).strip()}
            )
            theme_filter = sf3.selectbox("Theme", theme_opts, key=f"lm_theme_{pid}")

            filtered_papers = papers_view.copy()
            if paper_search:
                mask = (
                    filtered_papers[["Paper ID", "Title", "Authors", "Publication", "Year", "Theme"]]
                    .fillna("")
                    .astype(str)
                    .agg(" ".join, axis=1)
                    .str.lower()
                    .str.contains(paper_search, regex=False)
                )
                filtered_papers = filtered_papers[mask]
            if status_filter != "All statuses":
                filtered_papers = filtered_papers[filtered_papers["Status"].fillna("").str.strip() == status_filter]
            if theme_filter != "All themes":
                filtered_papers = filtered_papers[filtered_papers["Theme"].fillna("").str.strip() == theme_filter]

            st.caption(f"Showing {len(filtered_papers)} of {len(papers_view)} paper(s)")
            st.dataframe(filtered_papers.drop(columns=["id"]), use_container_width=True, hide_index=True)

        st.divider()
        st.subheader("📖 Paper Reader")

        if papers_view.empty:
            st.info("Add a paper before opening the reader.")
        else:
            paper_options = {
                f"{row['Paper ID']} — {row['Title']}": int(row["id"])
                for _, row in papers_view.iterrows()
            }
            selected_label = st.selectbox(
                "Choose a paper to read",
                list(paper_options.keys()),
                key="paper_reader_choice",
            )
            selected_paper_id = paper_options[selected_label]

            paper_row = q(
                "SELECT * FROM papers WHERE id=? AND project_id=?",
                (selected_paper_id, pid),
            ).iloc[0]

            paper_code = str(paper_row["paper_code"]).strip()
            papers_folder = ROOT / "papers"
            if cloud_enabled():
                try:
                    cache_papers(papers_folder)
                except Exception as exc:
                    st.warning(f"Could not load cloud research PDFs: {exc}")
                    papers_folder.mkdir(parents=True, exist_ok=True)
            else:
                papers_folder.mkdir(parents=True, exist_ok=True)

            st.markdown(f"**Selected paper:** {paper_code}")

            # Direct PDF Upload inside ROS
            with st.expander(f"⬆️ Upload or replace PDF for {paper_code}", expanded=False):
                uploaded_pdf = st.file_uploader(
                    "Drag and drop a PDF file here",
                    type=["pdf"],
                    key=f"pdf_uploader_{pid}_{selected_paper_id}",
                )
                if uploaded_pdf is not None:
                    if st.button("Save PDF to ROS", key=f"save_pdf_btn_{pid}_{selected_paper_id}"):
                        pdf_data = uploaded_pdf.getvalue()
                        if not pdf_data.startswith(b"%PDF-"):
                            st.error("The uploaded file is not a valid PDF.")
                        else:
                            safe_name = Path(uploaded_pdf.name).name.replace(" ", "_")
                            target_path = papers_folder / f"{paper_code}_{safe_name}"
                            if cloud_enabled():
                                try:
                                    upload_pdf(f"papers/{target_path.name}", pdf_data)
                                    target_path.write_bytes(pdf_data)  # session cache for existing readers
                                    st.success(f"Saved {target_path.name} to private ROS cloud storage.")
                                    st.rerun()
                                except Exception as exc:
                                    st.error(f"Cloud upload failed: {exc}")
                            else:
                                target_path.write_bytes(pdf_data)
                                st.success(f"Saved {target_path.name} to ROS.")
                                st.rerun()

            pdf_files = list(papers_folder.glob("*.pdf"))
            matching_files = sorted(
                [
                    file for file in pdf_files
                    if file.stem.upper() == paper_code.upper()
                    or file.stem.upper().startswith(paper_code.upper() + "_")
                ],
                key=lambda f: f.stat().st_mtime,
                reverse=True,
            )

            if matching_files:
                pdf_file = matching_files[0]
                st.caption(f"Selected PDF: {pdf_file.name}")

                try:
                    pdf_bytes = pdf_file.read_bytes()
                    if not pdf_bytes.startswith(b"%PDF-"):
                        st.error("The saved file is not a valid PDF.")
                    else:
                        st.subheader("📖 Read PDF inside ROS")
                        pdf_viewer(input=pdf_bytes, width="100%", height=900)
                        st.download_button(
                            "Download this paper's PDF",
                            data=pdf_bytes,
                            file_name=pdf_file.name,
                            mime="application/pdf",
                            key=f"download_pdf_{pid}_{selected_paper_id}",
                        )
                except OSError as exc:
                    st.error(f"Could not read the saved PDF: {exc}")
            else:
                st.warning(f"No PDF found for {paper_code} yet. Use the upload box above to add it directly.")


elif page == "Evidence Repository":
    st.subheader("Evidence Repository")
    if need_project():
        paper_codes = q("SELECT paper_code FROM papers WHERE project_id=? ORDER BY paper_code", (pid,))["paper_code"].tolist()
        tab_add, tab_edit = st.tabs(["Add evidence", "Edit existing evidence"])
        with tab_add:
            with st.form("evidence_add", clear_on_submit=True):
                a, b = st.columns(2)
                code = a.text_input("Evidence ID", placeholder="E056")
                paper = b.selectbox("Paper ID", [""] + paper_codes)
                claim = st.text_area("Claim / Evidence")
                source = a.text_input("Source name")
                year = b.text_input("Year")
                url = a.text_input("URL / DOI")
                page_loc = b.text_input("Page / location")
                notes = st.text_area("Notes")
                submit = st.form_submit_button("Save new evidence")
            if submit:
                if not code.strip() or not claim.strip():
                    st.error("Evidence ID and claim are required.")
                else:
                    try:
                        run(
                            "INSERT INTO evidence(project_id,evidence_code,paper_code,claim,source,year,url,page,notes) VALUES(?,?,?,?,?,?,?,?,?)",
                            (pid, code.strip(), paper, claim.strip(), source, year, url, page_loc, notes),
                        )
                        st.success(f"Saved {code.strip()}.")
                        st.rerun()
                    except IntegrityError:
                        st.error("That Evidence ID already exists in this project. Use Edit existing evidence to update it.")

        with tab_edit:
            evidence_df = q("SELECT * FROM evidence WHERE project_id=? ORDER BY evidence_code", (pid,))
            if evidence_df.empty:
                st.info("No evidence records to edit yet.")
            else:
                evidence_map = {f"{r.evidence_code} — {str(r.claim)[:90]}": int(r.id) for r in evidence_df.itertuples()}
                choice = st.selectbox("Choose evidence to edit", list(evidence_map), key="evidence_edit_choice")
                rec = evidence_df[evidence_df["id"] == evidence_map[choice]].iloc[0]
                with st.form("evidence_edit_form"):
                    new_code = st.text_input("Evidence ID", str(rec["evidence_code"]))
                    paper_options = [""] + paper_codes
                    current_paper = str(rec["paper_code"] or "")
                    paper_index = paper_options.index(current_paper) if current_paper in paper_options else 0
                    new_paper = st.selectbox("Paper ID", paper_options, index=paper_index)
                    new_claim = st.text_area("Claim / Evidence", str(rec["claim"] or ""))
                    a, b = st.columns(2)
                    new_source = a.text_input("Source name", str(rec["source"] or ""))
                    new_year = b.text_input("Year", str(rec["year"] or ""))
                    new_url = a.text_input("URL / DOI", str(rec["url"] or ""))
                    new_page = b.text_input("Page / location", str(rec["page"] or ""))
                    new_notes = st.text_area("Notes", str(rec["notes"] or ""))
                    update_evidence = st.form_submit_button("Update evidence")
                if update_evidence:
                    if not new_code.strip() or not new_claim.strip():
                        st.error("Evidence ID and claim are required.")
                    else:
                        try:
                            run(
                                "UPDATE evidence SET evidence_code=?,paper_code=?,claim=?,source=?,year=?,url=?,page=?,notes=? WHERE id=? AND project_id=?",
                                (new_code.strip(), new_paper, new_claim.strip(), new_source, new_year, new_url, new_page, new_notes, int(rec["id"]), pid),
                            )
                            st.success("Evidence updated.")
                            st.rerun()
                        except IntegrityError:
                            st.error("That Evidence ID is already used by another record in this project.")

                with st.expander(f"🗑️ Danger Zone: Delete {rec['evidence_code']}", expanded=False):
                    st.warning(f"Deleting **{rec['evidence_code']}** will permanently remove this evidence record.")
                    confirm_del_ev = st.checkbox(
                        f"I confirm I want to permanently delete evidence {rec['evidence_code']}",
                        key=f"confirm_del_ev_{pid}_{int(rec['id'])}",
                    )
                    del_ev_pw = st.text_input(
                        "Enter your Vault Passkey to confirm",
                        type="password",
                        key=f"pw_del_ev_{pid}_{int(rec['id'])}",
                    )
                    if st.button(
                        f"Delete {rec['evidence_code']}",
                        disabled=not confirm_del_ev,
                        key=f"btn_del_ev_{pid}_{int(rec['id'])}",
                    ):
                        if not verify_user_password(current_user, del_ev_pw):
                            st.error("Incorrect Vault Passkey. Evidence record was not deleted.")
                        else:
                            run("DELETE FROM evidence WHERE id=? AND project_id=?", (int(rec["id"]), pid))
                            st.success(f"Deleted evidence {rec['evidence_code']}.")
                            st.rerun()

        st.subheader("Current evidence")
        ev_view = q(
            """SELECT evidence_code AS 'Evidence ID', paper_code AS 'Paper ID',
                      claim AS 'Claim / Evidence', source AS Source,
                      year AS Year, page AS Page
               FROM evidence
               WHERE project_id=?
               ORDER BY evidence_code""",
            (pid,),
        )

        if ev_view.empty:
            st.info("No evidence records added yet.")
        else:
            ef1, ef2 = st.columns([2, 1])
            ev_search = ef1.text_input(
                "Search evidence",
                placeholder="Filter by ID, claim, source, year, or page...",
                key=f"ev_search_{pid}",
            ).strip().lower()

            ev_paper_opts = ["All papers", "Unlinked (no Paper ID)"] + sorted(
                {str(p).strip() for p in ev_view["Paper ID"].dropna() if str(p).strip()}
            )
            ev_paper_filter = ef2.selectbox("Filter by Paper ID", ev_paper_opts, key=f"ev_paper_filter_{pid}")

            filtered_ev = ev_view.copy()
            if ev_search:
                mask = (
                    filtered_ev[["Evidence ID", "Paper ID", "Claim / Evidence", "Source", "Year", "Page"]]
                    .fillna("")
                    .astype(str)
                    .agg(" ".join, axis=1)
                    .str.lower()
                    .str.contains(ev_search, regex=False)
                )
                filtered_ev = filtered_ev[mask]
            if ev_paper_filter == "Unlinked (no Paper ID)":
                filtered_ev = filtered_ev[filtered_ev["Paper ID"].fillna("").str.strip() == ""]
            elif ev_paper_filter != "All papers":
                filtered_ev = filtered_ev[filtered_ev["Paper ID"].fillna("").str.strip() == ev_paper_filter]

            st.caption(f"Showing {len(filtered_ev)} of {len(ev_view)} evidence record(s)")
            st.dataframe(filtered_ev, use_container_width=True, hide_index=True)


elif page == "Paper Analysis":
    st.subheader("Paper Analysis & Cross-Paper Synthesis")
    if need_project():
        paper_df = q(
            "SELECT paper_code, title, year, theme, theory, methodology, findings, author_gap FROM papers WHERE project_id=? ORDER BY paper_code",
            (pid,),
        )
        paper_codes = paper_df["paper_code"].tolist()

        if not paper_codes:
            st.info("Add a paper first in Literature Matrix.")
        else:
            tab_single, tab_synth, tab_ai = st.tabs([
                "Single-Paper Analysis",
                "Cross-Paper Synthesis",
                "🤖 AI Extraction",
            ])

            with tab_single:
                code = st.selectbox("Paper to analyse", paper_codes, key="analysis_paper")
                existing = q("SELECT * FROM analyses WHERE project_id=? AND paper_code=?", (pid, code))
                rec = existing.iloc[0] if not existing.empty else None
                with st.form("analysis_form"):
                    findings = st.text_area("Author-reported findings", str(rec["author_findings"] or "") if rec is not None else "")
                    stated = st.text_area("Author-stated gap", str(rec["author_gap"] or "") if rec is not None else "")
                    inferred = st.text_area("Researcher-inferred gap", str(rec["inferred_gap"] or "") if rec is not None else "")
                    reflection = st.text_area("Researcher's reflection", str(rec["reflection"] or "") if rec is not None else "")
                    contribution = st.text_area("Contribution to this study", str(rec["contribution"] or "") if rec is not None else "")
                    analysis_statuses = ["In Progress", "Reviewed", "Complete"]
                    old_status = str(rec["status"]) if rec is not None else "In Progress"
                    status = st.selectbox("Status", analysis_statuses, index=analysis_statuses.index(old_status) if old_status in analysis_statuses else 0)
                    submit = st.form_submit_button("Save / update analysis")
                if submit:
                    run(
                        """INSERT INTO analyses(project_id,paper_code,author_findings,author_gap,inferred_gap,reflection,contribution,status)
                            VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(project_id,paper_code) DO UPDATE SET
                            author_findings=excluded.author_findings,author_gap=excluded.author_gap,
                            inferred_gap=excluded.inferred_gap,reflection=excluded.reflection,
                            contribution=excluded.contribution,status=excluded.status""",
                        (pid, code, findings, stated, inferred, reflection, contribution, status),
                    )
                    st.success("Analysis saved.")
                    st.rerun()

                st.dataframe(
                    q(
                        """SELECT paper_code AS 'Paper ID', author_findings AS 'Author findings',
                                  author_gap AS 'Author-stated gap', inferred_gap AS 'Researcher-inferred gap',
                                  reflection AS 'Researcher reflection', contribution AS 'Contribution',
                                  status AS Status
                           FROM analyses WHERE project_id=? ORDER BY paper_code""",
                        (pid,),
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

            with tab_synth:
                st.caption("Compare theories, methodologies, and gaps side by side across multiple papers in the active project.")

                synth_df = q(
                    """SELECT p.paper_code AS 'Paper ID',
                              p.title AS 'Title',
                              p.year AS 'Year',
                              p.theme AS 'Theme',
                              p.theory AS 'Primary Theory',
                              p.methodology AS 'Methodology',
                              COALESCE(NULLIF(a.author_findings, ''), p.findings) AS 'Key Findings',
                              COALESCE(NULLIF(a.author_gap, ''), p.author_gap) AS 'Author-Stated Gap',
                              COALESCE(a.inferred_gap, '') AS 'Researcher-Inferred Gap',
                              COALESCE(a.contribution, '') AS 'Contribution',
                              COALESCE(a.status, 'Not Started') AS 'Analysis Status'
                       FROM papers p
                       LEFT JOIN analyses a
                         ON a.project_id = p.project_id AND a.paper_code = p.paper_code
                       WHERE p.project_id = ?
                       ORDER BY p.paper_code""",
                    (pid,),
                )

                f1, f2 = st.columns([2, 1])
                all_ids = synth_df["Paper ID"].tolist()
                selected_ids = f1.multiselect(
                    "Select papers to synthesize",
                    all_ids,
                    default=all_ids[:3] if len(all_ids) >= 3 else all_ids,
                    key="synth_paper_select",
                )
                themes = sorted({str(t).strip() for t in synth_df["Theme"].dropna() if str(t).strip()})
                theme_filter = f2.selectbox("Filter by theme", ["All themes"] + themes, key="synth_theme_filter")

                filtered_df = synth_df.copy()
                if selected_ids:
                    filtered_df = filtered_df[filtered_df["Paper ID"].isin(selected_ids)]
                if theme_filter != "All themes":
                    filtered_df = filtered_df[filtered_df["Theme"].fillna("").str.strip() == theme_filter]

                if filtered_df.empty:
                    st.info("No papers match the current selection.")
                else:
                    st.markdown("### Side-by-Side Comparison")
                    records = filtered_df.to_dict("records")
                    for idx in range(0, len(records), 3):
                        row_chunk = records[idx : idx + 3]
                        cols = st.columns(len(row_chunk))
                        for col, r in zip(cols, row_chunk):
                            with col:
                                st.markdown(
                                    f"""
                                    <div style="background:linear-gradient(145deg,#101925,#0c131d);border:1px solid #263342;border-top:3px solid #83dce4;border-radius:10px;padding:1rem;margin-bottom:1rem;">
                                        <div style="font-size:0.75rem;color:#83dce4;font-weight:700;letter-spacing:0.08em;">{r['Paper ID']} · {r['Year'] or 'N/A'}</div>
                                        <div style="font-size:0.95rem;color:#edf3f8;font-weight:700;margin:0.3rem 0 0.7rem 0;">{r['Title']}</div>
                                        <div style="font-size:0.8rem;color:#9aaabd;margin-bottom:0.4rem;"><b style="color:#edf3f8;">Theory:</b> {r['Primary Theory'] or '—'}</div>
                                        <div style="font-size:0.8rem;color:#9aaabd;margin-bottom:0.4rem;"><b style="color:#edf3f8;">Methodology:</b> {r['Methodology'] or '—'}</div>
                                        <div style="font-size:0.8rem;color:#e9bd7c;margin-bottom:0.4rem;"><b>Author-Stated Gap:</b> {r['Author-Stated Gap'] or '—'}</div>
                                        <div style="font-size:0.8rem;color:#c8a8ff;"><b>Inferred Gap:</b> {r['Researcher-Inferred Gap'] or '—'}</div>
                                    </div>
                                    """,
                                    unsafe_allow_html=True,
                                )

                    st.divider()
                    st.markdown("### Synthesis Matrix")
                    st.dataframe(filtered_df, use_container_width=True, hide_index=True)

                    st.download_button(
                        "Download Cross-Paper Synthesis (.csv)",
                        data=filtered_df.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"ROS_cross_paper_synthesis_project_{pid}.csv",
                        mime="text/csv",
                        key=f"download_synth_{pid}",
                    )

            with tab_ai:
                with conn() as c:
                    render_ai_extractor_tab(c, pid, ROOT / "papers")


elif page == "Research Gaps":
    st.subheader("Research Gaps")
    if need_project():
        gaps_df = q("SELECT * FROM gaps WHERE project_id=? ORDER BY gap_code", (pid,))
        papers_df = q("SELECT id,paper_code,title FROM papers WHERE project_id=? ORDER BY paper_code", (pid,))
        tab_add, tab_edit = st.tabs(["Add gap", "Edit gap and link papers"])
        with tab_add:
            with st.form("gap_add", clear_on_submit=True):
                code = st.text_input("Gap ID", placeholder="G001")
                statement = st.text_area("Gap statement")
                origin = st.selectbox("Origin", ["Author-stated", "Researcher-inferred", "AI-suggested (not implemented)"])
                rationale = st.text_area("Rationale")
                status = st.selectbox("Status", ["Under Review", "Accepted", "Rejected", "Needs More Evidence"])
                submit = st.form_submit_button("Save new gap")
            if submit:
                if not code.strip() or not statement.strip():
                    st.error("Gap ID and statement are required.")
                else:
                    try:
                        run("INSERT INTO gaps(project_id,gap_code,statement,origin,rationale,status) VALUES(?,?,?,?,?,?)", (pid, code.strip(), statement.strip(), origin, rationale, status))
                        st.success(f"Saved {code.strip()}.")
                        st.rerun()
                    except IntegrityError:
                        st.error("That Gap ID already exists. Use Edit gap and link papers to update it.")

        with tab_edit:
            gaps_df = q("SELECT * FROM gaps WHERE project_id=? ORDER BY gap_code", (pid,))
            if gaps_df.empty:
                st.info("No gaps to edit yet.")
            else:
                gap_map = {f"{r.gap_code} — {str(r.statement)[:90]}": int(r.id) for r in gaps_df.itertuples()}
                choice = st.selectbox("Choose gap", list(gap_map), key="gap_edit_choice")
                rec = gaps_df[gaps_df["id"] == gap_map[choice]].iloc[0]
                linked = q("SELECT paper_id FROM gap_papers WHERE gap_id=?", (int(rec["id"]),))["paper_id"].tolist()
                paper_labels = {f"{r.paper_code} — {r.title}": int(r.id) for r in papers_df.itertuples()}
                label_by_id = {v: k for k, v in paper_labels.items()}
                default_labels = [label_by_id[x] for x in linked if x in label_by_id]
                with st.form("gap_edit_form"):
                    new_code = st.text_input("Gap ID", str(rec["gap_code"]))
                    new_statement = st.text_area("Gap statement", str(rec["statement"] or ""))
                    origin_options = ["Author-stated", "Researcher-inferred", "AI-suggested (not implemented)"]
                    old_origin = str(rec["origin"])
                    new_origin = st.selectbox("Origin", origin_options, index=origin_options.index(old_origin) if old_origin in origin_options else 1)
                    new_rationale = st.text_area("Rationale", str(rec["rationale"] or ""))
                    gap_statuses = ["Under Review", "Accepted", "Rejected", "Needs More Evidence"]
                    old_gap_status = str(rec["status"])
                    new_status = st.selectbox("Status", gap_statuses, index=gap_statuses.index(old_gap_status) if old_gap_status in gap_statuses else 0)
                    selected_paper_labels = st.multiselect("Supporting papers", list(paper_labels), default=default_labels)
                    update_gap = st.form_submit_button("Update gap and paper links")
                if update_gap:
                    if not new_code.strip() or not new_statement.strip():
                        st.error("Gap ID and statement are required.")
                    else:
                        try:
                            run("UPDATE gaps SET gap_code=?,statement=?,origin=?,rationale=?,status=? WHERE id=? AND project_id=?", (new_code.strip(), new_statement.strip(), new_origin, new_rationale, new_status, int(rec["id"]), pid))
                            selected_ids = [paper_labels[x] for x in selected_paper_labels]
                            set_links("gap_papers", "gap_id", int(rec["id"]), "paper_id", selected_ids, "relationship_note", "")
                            st.success("Gap updated. Paper-to-gap links saved.")
                            st.rerun()
                        except IntegrityError:
                            st.error("That Gap ID is already used by another gap in this project.")

                with st.expander(f"🗑️ Danger Zone: Delete {rec['gap_code']}", expanded=False):
                    q_links = int(q("SELECT COUNT(*) AS n FROM question_gaps WHERE gap_id=?", (int(rec["id"]),)).iloc[0]["n"])
                    p_links = int(q("SELECT COUNT(*) AS n FROM gap_papers WHERE gap_id=?", (int(rec["id"]),)).iloc[0]["n"])
                    st.warning(
                        f"Deleting **{rec['gap_code']}** will permanently remove this gap along with "
                        f"**{q_links}** question link(s) and **{p_links}** paper link(s)."
                    )
                    confirm_del_gap = st.checkbox(
                        f"I confirm I want to permanently delete gap {rec['gap_code']}",
                        key=f"confirm_del_gap_{pid}_{int(rec['id'])}",
                    )
                    del_gap_pw = st.text_input(
                        "Enter your Vault Passkey to confirm",
                        type="password",
                        key=f"pw_del_gap_{pid}_{int(rec['id'])}",
                    )
                    if st.button(
                        f"Delete {rec['gap_code']}",
                        disabled=not confirm_del_gap,
                        key=f"btn_del_gap_{pid}_{int(rec['id'])}",
                    ):
                        if not verify_user_password(current_user, del_gap_pw):
                            st.error("Incorrect Vault Passkey. Gap was not deleted.")
                        else:
                            run("DELETE FROM gaps WHERE id=? AND project_id=?", (int(rec["id"]), pid))
                            st.success(f"Deleted gap {rec['gap_code']}.")
                            st.rerun()

        st.subheader("Current gaps")
        st.dataframe(
            q(
                """SELECT g.gap_code AS 'Gap ID',g.statement AS 'Gap Statement',g.origin AS Origin,g.rationale AS Rationale,g.status AS Status,
                          GROUP_CONCAT(p.paper_code, ', ') AS 'Supporting papers'
                    FROM gaps g LEFT JOIN gap_papers gp ON gp.gap_id=g.id LEFT JOIN papers p ON p.id=gp.paper_id
                    WHERE g.project_id=? GROUP BY g.id ORDER BY g.gap_code""",
                (pid,),
            ),
            use_container_width=True,
            hide_index=True,
        )


elif page == "Research Questions":
    st.subheader("Research Questions")
    if need_project():
        gaps_df = q("SELECT id,gap_code,statement FROM gaps WHERE project_id=? ORDER BY gap_code", (pid,))
        questions_df = q("SELECT * FROM questions WHERE project_id=? ORDER BY question_code", (pid,))
        tab_add, tab_edit = st.tabs(["Add question", "Edit question and gap links"])
        gap_labels = {f"{r.gap_code} — {r.statement[:80]}": int(r.id) for r in gaps_df.itertuples()}
        with tab_add:
            with st.form("question_add", clear_on_submit=True):
                code = st.text_input("Question ID", placeholder="RQ01")
                question = st.text_area("Question text")
                kind = st.selectbox("Question type", ["Main Question", "Sub-question"])
                status = st.selectbox("Status", ["Draft", "Under Review", "Approved", "Retired"])
                selected = st.multiselect("Link to gaps", list(gap_labels))
                submit = st.form_submit_button("Save new question")
            if submit:
                if not code.strip() or not question.strip():
                    st.error("Question ID and question are required.")
                else:
                    try:
                        with conn() as c:
                            cur = c.execute("INSERT INTO questions(project_id,question_code,question,kind,status) VALUES(?,?,?,?,?)", (pid, code.strip(), question.strip(), kind, status))
                            qid = cur.lastrowid
                            c.executemany("INSERT OR IGNORE INTO question_gaps(question_id,gap_id) VALUES(?,?)", [(qid, gap_labels[x]) for x in selected])
                        st.success(f"Saved {code.strip()}.")
                        st.rerun()
                    except IntegrityError:
                        st.error("That Question ID already exists. Use Edit question and gap links to update it.")

        with tab_edit:
            questions_df = q("SELECT * FROM questions WHERE project_id=? ORDER BY question_code", (pid,))
            if questions_df.empty:
                st.info("No questions to edit yet.")
            else:
                q_map = {f"{r.question_code} — {str(r.question)[:90]}": int(r.id) for r in questions_df.itertuples()}
                choice = st.selectbox("Choose question", list(q_map), key="question_edit_choice")
                rec = questions_df[questions_df["id"] == q_map[choice]].iloc[0]
                linked_ids = q("SELECT gap_id FROM question_gaps WHERE question_id=?", (int(rec["id"]),))["gap_id"].tolist()
                gap_label_by_id = {v: k for k, v in gap_labels.items()}
                default_gaps = [gap_label_by_id[x] for x in linked_ids if x in gap_label_by_id]
                with st.form("question_edit_form"):
                    new_code = st.text_input("Question ID", str(rec["question_code"]))
                    new_question = st.text_area("Question text", str(rec["question"] or ""))
                    kinds = ["Main Question", "Sub-question"]
                    old_kind = str(rec["kind"])
                    new_kind = st.selectbox("Question type", kinds, index=kinds.index(old_kind) if old_kind in kinds else 1)
                    statuses = ["Draft", "Under Review", "Approved", "Retired"]
                    old_status = str(rec["status"])
                    new_status = st.selectbox("Status", statuses, index=statuses.index(old_status) if old_status in statuses else 0)
                    selected_gaps = st.multiselect("Link to gaps", list(gap_labels), default=default_gaps)
                    update_question = st.form_submit_button("Update question and gap links")
                if update_question:
                    if not new_code.strip() or not new_question.strip():
                        st.error("Question ID and question are required.")
                    else:
                        try:
                            run("UPDATE questions SET question_code=?,question=?,kind=?,status=? WHERE id=? AND project_id=?", (new_code.strip(), new_question.strip(), new_kind, new_status, int(rec["id"]), pid))
                            set_links("question_gaps", "question_id", int(rec["id"]), "gap_id", [gap_labels[x] for x in selected_gaps])
                            st.success("Question updated. Gap links saved.")
                            st.rerun()
                        except IntegrityError:
                            st.error("That Question ID is already used by another question in this project.")

                with st.expander(f"🗑️ Danger Zone: Delete {rec['question_code']}", expanded=False):
                    g_links = int(q("SELECT COUNT(*) AS n FROM question_gaps WHERE question_id=?", (int(rec["id"]),)).iloc[0]["n"])
                    st.warning(
                        f"Deleting **{rec['question_code']}** will permanently remove this question and its **{g_links}** gap link(s)."
                    )
                    confirm_del_q = st.checkbox(
                        f"I confirm I want to permanently delete question {rec['question_code']}",
                        key=f"confirm_del_q_{pid}_{int(rec['id'])}",
                    )
                    del_q_pw = st.text_input(
                        "Enter your Vault Passkey to confirm",
                        type="password",
                        key=f"pw_del_q_{pid}_{int(rec['id'])}",
                    )
                    if st.button(
                        f"Delete {rec['question_code']}",
                        disabled=not confirm_del_q,
                        key=f"btn_del_q_{pid}_{int(rec['id'])}",
                    ):
                        if not verify_user_password(current_user, del_q_pw):
                            st.error("Incorrect Vault Passkey. Question was not deleted.")
                        else:
                            run("DELETE FROM questions WHERE id=? AND project_id=?", (int(rec["id"]), pid))
                            st.success(f"Deleted question {rec['question_code']}.")
                            st.rerun()

        st.subheader("Current questions")
        st.dataframe(
            q(
                """SELECT q.question_code AS 'Question ID',q.question AS Question,q.kind AS Type,q.status AS Status,
                          GROUP_CONCAT(g.gap_code, ', ') AS 'Linked gaps'
                    FROM questions q LEFT JOIN question_gaps qg ON q.id=qg.question_id LEFT JOIN gaps g ON g.id=qg.gap_id
                    WHERE q.project_id=? GROUP BY q.id ORDER BY q.question_code""",
                (pid,),
            ),
            use_container_width=True,
            hide_index=True,
        )


elif page == "Traceability":
    st.subheader("Traceability Inspector")
    st.caption("Review the structural integrity of your research: Question → Gap → Supporting paper → Evidence")

    if need_project():
        st.markdown("""
        <style>
        .chain-box {
            background: linear-gradient(145deg, #101925, #0c131d);
            border: 1px solid #263342;
            border-radius: 8px;
            padding: 1.2rem;
            margin-bottom: 0.8rem;
            box-shadow: 0 4px 6px rgba(0,0,0,0.2);
        }
        .chain-q { border-left: 4px solid #85dce4; }
        .chain-g { border-left: 4px solid #e9bd7c; margin-left: 2rem; }
        .chain-p { border-left: 4px solid #85c9a8; margin-left: 4rem; }
        .chain-e { border-left: 4px solid #c8a8ff; margin-left: 6rem; }
        .chain-tag {
            font-size: 0.65rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.1em;
            padding: 0.2rem 0.4rem;
            border-radius: 4px;
            background: #1f2b39;
            color: #8ea1b5;
            margin-bottom: 0.5rem;
            display: inline-block;
        }
        .chain-missing {
            border-left: 4px solid #ff6b6b !important;
            background: linear-gradient(145deg, #1a1010, #160c0c) !important;
            color: #ff6b6b !important;
            font-style: italic;
        }
        </style>
        """, unsafe_allow_html=True)

        proj_rec = q("SELECT * FROM projects WHERE id=?", (pid,)).iloc[0]
        q_no_gaps = int(q("SELECT COUNT(*) AS n FROM questions q LEFT JOIN question_gaps qg ON qg.question_id=q.id WHERE q.project_id=? AND qg.question_id IS NULL", (pid,)).iloc[0]["n"])
        g_no_papers = int(q("SELECT COUNT(*) AS n FROM gaps g LEFT JOIN gap_papers gp ON gp.gap_id=g.id WHERE g.project_id=? AND gp.gap_id IS NULL", (pid,)).iloc[0]["n"])
        p_no_evidence = int(q("SELECT COUNT(*) AS n FROM papers p LEFT JOIN evidence e ON e.project_id=p.project_id AND e.paper_code=p.paper_code WHERE p.project_id=? AND e.id IS NULL", (pid,)).iloc[0]["n"])

        def collect_traceability_data(question_rows):
            """Collect structured Question -> Gap -> Paper -> Evidence data for all export formats."""
            structured = []
            for q_row in question_rows.itertuples():
                q_item = {
                    "question_code": str(q_row.question_code or ""),
                    "question": str(q_row.question or ""),
                    "kind": str(q_row.kind or ""),
                    "status": str(q_row.status or ""),
                    "gaps": [],
                }
                lgaps = q(
                    """SELECT g.id, g.gap_code, g.statement, g.origin, g.rationale, g.status
                       FROM gaps g JOIN question_gaps qg ON qg.gap_id=g.id
                       WHERE qg.question_id=? AND g.project_id=? ORDER BY g.gap_code""",
                    (int(q_row.id), pid),
                )
                for g_row in lgaps.itertuples():
                    g_item = {
                        "gap_code": str(g_row.gap_code or ""),
                        "statement": str(g_row.statement or ""),
                        "origin": str(g_row.origin or ""),
                        "rationale": str(g_row.rationale or ""),
                        "status": str(g_row.status or ""),
                        "papers": [],
                    }
                    lpapers = q(
                        """SELECT p.id, p.paper_code, p.title, p.authors, p.publication, p.year,
                                  p.theme, p.theory, p.methodology, p.findings, p.author_gap, p.relevance, p.status
                           FROM papers p JOIN gap_papers gp ON gp.paper_id=p.id
                           WHERE gp.gap_id=? AND p.project_id=? ORDER BY p.paper_code""",
                        (int(g_row.id), pid),
                    )
                    for p_row in lpapers.itertuples():
                        ev_df = q(
                            """SELECT evidence_code, claim, source, year, page, url, notes
                               FROM evidence WHERE project_id=? AND paper_code=? ORDER BY evidence_code""",
                            (pid, p_row.paper_code),
                        )
                        p_item = {
                            "paper_code": str(p_row.paper_code or ""),
                            "title": str(p_row.title or ""),
                            "authors": str(p_row.authors or ""),
                            "publication": str(p_row.publication or ""),
                            "year": str(p_row.year or ""),
                            "theme": str(p_row.theme or ""),
                            "theory": str(p_row.theory or ""),
                            "methodology": str(p_row.methodology or ""),
                            "findings": str(p_row.findings or ""),
                            "author_gap": str(p_row.author_gap or ""),
                            "relevance": str(p_row.relevance or ""),
                            "status": str(p_row.status or ""),
                            "evidence": [
                                {
                                    "evidence_code": str(ev.evidence_code or ""),
                                    "claim": str(ev.claim or ""),
                                    "source": str(ev.source or ""),
                                    "year": str(ev.year or ""),
                                    "page": str(ev.page or ""),
                                    "url": str(ev.url or ""),
                                    "notes": str(ev.notes or ""),
                                }
                                for ev in ev_df.itertuples()
                            ],
                        }
                        g_item["papers"].append(p_item)
                    q_item["gaps"].append(g_item)
                structured.append(q_item)
            return structured

        def build_traceability_markdown(data):
            lines = [
                f"# ROS Traceability Report — {proj_rec['project_code']}",
                "",
                f"**Project Title:** {proj_rec['title']}",
                f"**Research Type:** {proj_rec['research_type'] or 'N/A'} | **Phase:** {proj_rec['phase']} | **Status:** {proj_rec['status']}",
                "",
                "## Traceability Audit Summary",
                f"- Questions missing gaps: **{q_no_gaps}**",
                f"- Gaps missing supporting papers: **{g_no_papers}**",
                f"- Papers missing evidence records: **{p_no_evidence}**",
                "",
                "---",
                "",
            ]
            for q_item in data:
                lines.append(f"## {q_item['question_code']}: {q_item['question']}")
                lines.append(f"- **Type:** {q_item['kind']} | **Status:** {q_item['status']}")
                lines.append("")
                if not q_item["gaps"]:
                    lines.append("> ⚠️ **Chain broken:** No research gaps linked to this question.\n")
                    continue
                for g_item in q_item["gaps"]:
                    lines.append(f"### Gap {g_item['gap_code']} ({g_item['origin']} · {g_item['status']})")
                    lines.append(g_item["statement"])
                    if g_item["rationale"]:
                        lines.append(f"- **Rationale:** {g_item['rationale']}")
                    lines.append("")
                    if not g_item["papers"]:
                        lines.append("> ⚠️ **Chain broken:** No supporting papers linked to this gap.\n")
                        continue
                    for p_item in g_item["papers"]:
                        pub_info = " · ".join(x for x in [p_item["authors"], p_item["publication"], p_item["year"]] if x)
                        lines.append(f"#### Supporting Paper {p_item['paper_code']} — {p_item['title']}")
                        if pub_info:
                            lines.append(f"_{pub_info}_")
                        lines.append("")
                        if not p_item["evidence"]:
                            lines.append("> ⚠️ **Chain incomplete:** No evidence records linked to this paper.\n")
                        else:
                            lines.append("| Evidence ID | Claim / Evidence | Source | Page | URL / DOI |")
                            lines.append("| :--- | :--- | :--- | :--- | :--- |")
                            for ev in p_item["evidence"]:
                                c = ev["claim"].replace("\n", " ").replace("|", "\\|")
                                s = ev["source"].replace("|", "\\|")
                                pg = ev["page"].replace("|", "\\|")
                                u = ev["url"].replace("|", "\\|")
                                lines.append(f"| {ev['evidence_code']} | {c} | {s} | {pg} | {u} |")
                            lines.append("")
                lines.append("---\n")
            return "\n".join(lines)

        def build_traceability_docx(data):
            from docx import Document
            from docx.shared import Pt, RGBColor

            doc = Document()
            doc.add_heading(f"ROS Traceability Report — {proj_rec['project_code']}", level=0)

            meta = doc.add_paragraph()
            meta.add_run("Project Title: ").bold = True
            meta.add_run(f"{proj_rec['title']}\n")
            meta.add_run("Research Type: ").bold = True
            meta.add_run(f"{proj_rec['research_type'] or 'N/A'}  |  ")
            meta.add_run("Phase: ").bold = True
            meta.add_run(f"{proj_rec['phase']}  |  ")
            meta.add_run("Status: ").bold = True
            meta.add_run(f"{proj_rec['status']}")

            doc.add_heading("Traceability Audit Summary", level=1)
            for label, val in [
                ("Questions missing gaps", q_no_gaps),
                ("Gaps missing supporting papers", g_no_papers),
                ("Papers missing evidence records", p_no_evidence),
            ]:
                p = doc.add_paragraph(style="List Bullet")
                p.add_run(f"{label}: ")
                p.add_run(str(val)).bold = True

            for q_item in data:
                doc.add_heading(f"{q_item['question_code']}: {q_item['question']}", level=1)
                qp = doc.add_paragraph()
                qp.add_run(f"Type: {q_item['kind']}  |  Status: {q_item['status']}").italic = True

                if not q_item["gaps"]:
                    warn = doc.add_paragraph("⚠ Chain broken: No research gaps linked to this question.")
                    warn.runs[0].font.color.rgb = RGBColor(0xC0, 0x39, 0x2B)
                    continue

                for g_item in q_item["gaps"]:
                    doc.add_heading(f"Gap {g_item['gap_code']} ({g_item['origin']} · {g_item['status']})", level=2)
                    doc.add_paragraph(g_item["statement"])
                    if g_item["rationale"]:
                        rp = doc.add_paragraph()
                        rp.add_run("Rationale: ").bold = True
                        rp.add_run(g_item["rationale"])

                    if not g_item["papers"]:
                        warn = doc.add_paragraph("⚠ Chain broken: No supporting papers linked to this gap.")
                        warn.runs[0].font.color.rgb = RGBColor(0xC0, 0x39, 0x2B)
                        continue

                    for p_item in g_item["papers"]:
                        doc.add_heading(f"Supporting Paper {p_item['paper_code']} — {p_item['title']}", level=3)
                        pub_info = " · ".join(x for x in [p_item["authors"], p_item["publication"], p_item["year"]] if x)
                        if pub_info:
                            pp = doc.add_paragraph()
                            pp.add_run(pub_info).italic = True

                        details = [
                            ("Theme", p_item["theme"]),
                            ("Primary Theory", p_item["theory"]),
                            ("Methodology", p_item["methodology"]),
                            ("Key Findings", p_item["findings"]),
                            ("Author-Stated Gap", p_item["author_gap"]),
                            ("Relevance", p_item["relevance"]),
                        ]
                        for d_label, d_val in details:
                            if d_val:
                                dp = doc.add_paragraph()
                                dp.add_run(f"{d_label}: ").bold = True
                                dp.add_run(d_val)

                        if not p_item["evidence"]:
                            warn = doc.add_paragraph("⚠ Chain incomplete: No evidence records linked to this paper.")
                            warn.runs[0].font.color.rgb = RGBColor(0xC0, 0x39, 0x2B)
                        else:
                            table = doc.add_table(rows=1, cols=5)
                            table.style = "Table Grid"
                            headers = ["Evidence ID", "Claim / Evidence", "Source", "Page", "URL / DOI"]
                            for i, h_text in enumerate(headers):
                                cell = table.rows[0].cells[i]
                                cell.text = h_text
                                for run_obj in cell.paragraphs[0].runs:
                                    run_obj.bold = True
                                    run_obj.font.size = Pt(9)
                            for ev in p_item["evidence"]:
                                row_cells = table.add_row().cells
                                values = [ev["evidence_code"], ev["claim"], ev["source"], ev["page"], ev["url"]]
                                for i, val in enumerate(values):
                                    row_cells[i].text = val
                                    for run_obj in row_cells[i].paragraphs[0].runs:
                                        run_obj.font.size = Pt(9)
                            doc.add_paragraph()

            buf = io.BytesIO()
            doc.save(buf)
            return buf.getvalue()

        def build_traceability_excel(data):
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Font, PatternFill

            wb = Workbook()
            header_fill = PatternFill("solid", fgColor="1F4E78")
            header_font = Font(bold=True, color="FFFFFF")
            wrap_align = Alignment(wrap_text=True, vertical="top")

            def style_sheet(ws, col_widths):
                for cell in ws[1]:
                    cell.fill = header_fill
                    cell.font = header_font
                    cell.alignment = Alignment(vertical="center")
                for row in ws.iter_rows(min_row=2):
                    for cell in row:
                        cell.alignment = wrap_align
                for col_letter, width in col_widths.items():
                    ws.column_dimensions[col_letter].width = width
                ws.freeze_panes = "A2"

            ws_sum = wb.active
            ws_sum.title = "Summary"
            ws_sum.append(["Field", "Value"])
            for k, v in [
                ("Project Code", proj_rec["project_code"]),
                ("Project Title", proj_rec["title"]),
                ("Research Type", proj_rec["research_type"] or "N/A"),
                ("Phase", proj_rec["phase"]),
                ("Status", proj_rec["status"]),
                ("Questions Missing Gaps", q_no_gaps),
                ("Gaps Missing Supporting Papers", g_no_papers),
                ("Papers Missing Evidence", p_no_evidence),
            ]:
                ws_sum.append([k, v])
            style_sheet(ws_sum, {"A": 32, "B": 75})

            ws_chain = wb.create_sheet("Traceability_Chain")
            ws_chain.append([
                "Question ID", "Research Question", "Gap ID", "Gap Statement", "Gap Origin",
                "Paper ID", "Paper Title", "Authors", "Year", "Evidence ID", "Claim / Evidence", "Source", "Page", "URL / DOI"
            ])
            seen_papers = {}
            seen_evidence = {}

            for q_item in data:
                if not q_item["gaps"]:
                    ws_chain.append([q_item["question_code"], q_item["question"], "MISSING", "", "", "", "", "", "", "", "", "", "", ""])
                    continue
                for g_item in q_item["gaps"]:
                    if not g_item["papers"]:
                        ws_chain.append([q_item["question_code"], q_item["question"], g_item["gap_code"], g_item["statement"], g_item["origin"], "MISSING", "", "", "", "", "", "", "", ""])
                        continue
                    for p_item in g_item["papers"]:
                        seen_papers[p_item["paper_code"]] = p_item
                        if not p_item["evidence"]:
                            ws_chain.append([
                                q_item["question_code"], q_item["question"], g_item["gap_code"], g_item["statement"], g_item["origin"],
                                p_item["paper_code"], p_item["title"], p_item["authors"], p_item["year"], "MISSING", "", "", "", ""
                            ])
                        else:
                            for ev in p_item["evidence"]:
                                seen_evidence[(p_item["paper_code"], ev["evidence_code"])] = ev
                                ws_chain.append([
                                    q_item["question_code"], q_item["question"], g_item["gap_code"], g_item["statement"], g_item["origin"],
                                    p_item["paper_code"], p_item["title"], p_item["authors"], p_item["year"],
                                    ev["evidence_code"], ev["claim"], ev["source"], ev["page"], ev["url"]
                                ])
            style_sheet(ws_chain, {
                "A": 14, "B": 36, "C": 12, "D": 38, "E": 20, "F": 12, "G": 36,
                "H": 24, "I": 8, "J": 14, "K": 48, "L": 18, "M": 14, "N": 28
            })

            ws_papers = wb.create_sheet("Supporting_Papers")
            ws_papers.append([
                "Paper ID", "Title", "Authors", "Publication", "Year", "Theme",
                "Primary Theory", "Methodology", "Key Findings", "Author-Stated Gap", "Relevance", "Status"
            ])
            for p_code in sorted(seen_papers):
                p_item = seen_papers[p_code]
                ws_papers.append([
                    p_item["paper_code"], p_item["title"], p_item["authors"], p_item["publication"],
                    p_item["year"], p_item["theme"], p_item["theory"], p_item["methodology"],
                    p_item["findings"], p_item["author_gap"], p_item["relevance"], p_item["status"]
                ])
            style_sheet(ws_papers, {
                "A": 12, "B": 38, "C": 24, "D": 22, "E": 8, "F": 20,
                "G": 24, "H": 30, "I": 44, "J": 44, "K": 36, "L": 14
            })

            ws_ev = wb.create_sheet("Evidence_Log")
            ws_ev.append(["Paper ID", "Evidence ID", "Claim / Evidence", "Source", "Year", "Page", "URL / DOI", "Notes"])
            for (p_code, _), ev in sorted(seen_evidence.items()):
                ws_ev.append([p_code, ev["evidence_code"], ev["claim"], ev["source"], ev["year"], ev["page"], ev["url"], ev["notes"]])
            style_sheet(ws_ev, {"A": 12, "B": 14, "C": 50, "D": 20, "E": 8, "F": 14, "G": 28, "H": 30})

            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()

        with st.expander("System-Wide Traceability Audit (Click to expand)"):
            ac1, ac2, ac3 = st.columns(3)
            ac1.metric("Questions missing gaps", q_no_gaps)
            ac2.metric("Gaps missing papers", g_no_papers)
            ac3.metric("Papers missing evidence", p_no_evidence)

        qs = q("SELECT id, question_code, question, kind, status FROM questions WHERE project_id=? ORDER BY question_code", (pid,))

        if qs.empty:
            st.info("No research questions found. Create one first.")
        else:
            q_labels = {f"{r.question_code} — {r.question}": int(r.id) for r in qs.itertuples()}
            selected_q_label = st.selectbox("Select a Research Question to inspect its evidence chain:", list(q_labels.keys()))
            qid = q_labels[selected_q_label]
            selected_q_df = qs[qs["id"] == qid]
            selected_q = selected_q_df.iloc[0]

            export_scope = st.radio(
                "Export scope",
                [f"Selected question only ({selected_q['question_code']})", f"Full project ({proj_rec['project_code']})"],
                horizontal=True,
                key=f"trace_export_scope_{pid}",
            )
            export_df = selected_q_df if export_scope.startswith("Selected") else qs
            file_tag = selected_q["question_code"] if export_scope.startswith("Selected") else "full_report"
            export_data = collect_traceability_data(export_df)

            b1, b2, b3 = st.columns(3)
            with b1:
                try:
                    docx_bytes = build_traceability_docx(export_data)
                    st.download_button(
                        "📄 Download Word (.docx)",
                        data=docx_bytes,
                        file_name=f"ROS_{proj_rec['project_code']}_{file_tag}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        key=f"dl_docx_{pid}_{file_tag}",
                    )
                except ImportError:
                    st.info("Install `python-docx` to enable Word export.")
            with b2:
                try:
                    xlsx_bytes = build_traceability_excel(export_data)
                    st.download_button(
                        "📊 Download Excel (.xlsx)",
                        data=xlsx_bytes,
                        file_name=f"ROS_{proj_rec['project_code']}_{file_tag}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key=f"dl_xlsx_{pid}_{file_tag}",
                    )
                except ImportError:
                    st.info("Install `openpyxl` to enable Excel export.")
            with b3:
                st.download_button(
                    "📝 Download Markdown (.md)",
                    data=build_traceability_markdown(export_data).encode("utf-8"),
                    file_name=f"ROS_{proj_rec['project_code']}_{file_tag}.md",
                    mime="text/markdown",
                    key=f"dl_md_{pid}_{file_tag}",
                )

            st.divider()

            st.markdown(f"""
            <div class="chain-box chain-q">
                <div class="chain-tag">Research Question • {selected_q['question_code']}</div>
                <div style="font-size:1.1rem; color:#edf3f8; font-weight:600; margin-bottom: 0.3rem;">{selected_q['question']}</div>
                <div style="font-size:0.8rem; color:#9aaabd;">Type: {selected_q['kind']}  |  Status: {selected_q['status']}</div>
            </div>
            """, unsafe_allow_html=True)

            linked_gaps = q(
                """SELECT g.id, g.gap_code, g.statement, g.origin, g.status
                   FROM gaps g JOIN question_gaps qg ON qg.gap_id=g.id
                   WHERE qg.question_id=? AND g.project_id=? ORDER BY g.gap_code""",
                (qid, pid),
            )

            if linked_gaps.empty:
                st.markdown('<div class="chain-box chain-g chain-missing">⚠️ No research gaps linked to this question. Chain broken.</div>', unsafe_allow_html=True)
            else:
                for gap in linked_gaps.itertuples():
                    st.markdown(f"""
                    <div class="chain-box chain-g">
                        <div class="chain-tag">Research Gap • {gap.gap_code}</div>
                        <div style="color:#edf3f8; font-weight:500; margin-bottom: 0.3rem;">{gap.statement}</div>
                        <div style="font-size:0.8rem; color:#9aaabd;">Origin: {gap.origin}  |  Status: {gap.status}</div>
                    </div>
                    """, unsafe_allow_html=True)

                    linked_papers = q(
                        """SELECT p.id, p.paper_code, p.title, p.authors, p.year
                           FROM papers p JOIN gap_papers gp ON gp.paper_id=p.id
                           WHERE gp.gap_id=? AND p.project_id=? ORDER BY p.paper_code""",
                        (int(gap.id), pid),
                    )

                    if linked_papers.empty:
                        st.markdown('<div class="chain-box chain-p chain-missing">⚠️ No supporting papers linked to this gap. Chain broken.</div>', unsafe_allow_html=True)
                    else:
                        for paper in linked_papers.itertuples():
                            st.markdown(f"""
                            <div class="chain-box chain-p">
                                <div class="chain-tag">Supporting Paper • {paper.paper_code}</div>
                                <div style="color:#edf3f8; font-weight:500;">{paper.title}</div>
                                <div style="font-size:0.8rem; color:#9aaabd;">{paper.authors} ({paper.year})</div>
                            </div>
                            """, unsafe_allow_html=True)

                            evidence = q(
                                """SELECT evidence_code, claim, source, page
                                   FROM evidence WHERE project_id=? AND paper_code=? ORDER BY evidence_code""",
                                (pid, paper.paper_code),
                            )

                            if evidence.empty:
                                st.markdown('<div class="chain-box chain-e chain-missing">⚠️ No evidence extracted from this paper yet. Chain incomplete.</div>', unsafe_allow_html=True)
                            else:
                                for ev in evidence.itertuples():
                                    page_str = f" (Page: {ev.page})" if ev.page else ""
                                    st.markdown(f"""
                                    <div class="chain-box chain-e">
                                        <div class="chain-tag">Evidence • {ev.evidence_code}</div>
                                        <div style="color:#edf3f8;">"{ev.claim}"</div>
                                        <div style="font-size:0.8rem; color:#9aaabd; margin-top: 0.3rem;">Source: {ev.source}{page_str}</div>
                                    </div>
                                    """, unsafe_allow_html=True)


elif page == "Living Research Field":
    st.subheader("Living Research Field")

    if pid is None:
        st.info("Select or create a project to begin.")
    else:
        st.markdown("""
        <style>
        .ros-kicker{color:#83dce4;letter-spacing:.18em;font-size:.68rem;font-weight:700}
        .ros-title{font-size:clamp(1.9rem,3.4vw,3rem);font-weight:760;letter-spacing:-.05em;line-height:1.04;margin:.3rem 0}
        .ros-sub,.muted{color:#9aaabd;line-height:1.55}
        .panel{border:1px solid #263342;background:linear-gradient(145deg,#101925,#0c131d);border-radius:16px;padding:1rem}
        .label{text-transform:uppercase;letter-spacing:.14em;font-size:.67rem;color:#8ea1b5;font-weight:700}
        </style>""", unsafe_allow_html=True)

        st.markdown('<div class="ros-kicker">ROS / RESEARCH FIELD</div><div class="ros-title">The Living Research Field</div><div class="ros-sub">Explore the structure of your research, then open the original source in the same workspace.</div>', unsafe_allow_html=True)

        papers_df = q("SELECT id, paper_code, title FROM papers WHERE project_id=? ORDER BY paper_code", (pid,))
        evidence_df = q("SELECT evidence_code, paper_code FROM evidence WHERE project_id=? AND paper_code IS NOT NULL AND TRIM(paper_code) != ''", (pid,))

        papers_dir = ROOT / "papers"
        if cloud_enabled():
            try:
                cache_papers(papers_dir)
            except Exception as exc:
                st.warning(f"Could not load cloud PDFs for the research field: {exc}")
        pdf_count = 0
        papers_with_pdfs = []

        for _, row in papers_df.iterrows():
            p_code = str(row["paper_code"]).strip()
            title = str(row["title"])
            matches = list(papers_dir.glob(f"{p_code}*.pdf")) if papers_dir.exists() else []
            pdf_file = matches[0] if matches else None
            if pdf_file:
                pdf_count += 1
            papers_with_pdfs.append({"id": p_code, "title": title, "pdf": pdf_file})

        m1, m2, m3 = st.columns(3)
        m1.metric("Papers loaded", len(papers_with_pdfs))
        m2.metric("PDFs matched", pdf_count)

        project_info = q("SELECT project_code FROM projects WHERE id=?", (pid,)).iloc[0]
        m3.metric("Workspace", project_info["project_code"])

        st.caption(f"Evidence-to-paper links loaded from explicit database rows: {len(evidence_df)}. Only links whose paper IDs match a visible paper are drawn.")

        questions_df = q("SELECT id, question_code, question FROM questions WHERE project_id=? ORDER BY question_code", (pid,))
        gaps_df = q("SELECT id, gap_code, statement FROM gaps WHERE project_id=? ORDER BY gap_code", (pid,))
        qg_df = q(
            """SELECT q.question_code, g.gap_code
               FROM question_gaps qg
               JOIN questions q ON q.id = qg.question_id
               JOIN gaps g ON g.id = qg.gap_id
               WHERE q.project_id=? AND g.project_id=?""",
            (pid, pid),
        )
        gp_df = q(
            """SELECT g.gap_code, p.paper_code
               FROM gap_papers gp
               JOIN gaps g ON g.id = gp.gap_id
               JOIN papers p ON p.id = gp.paper_id
               WHERE g.project_id=? AND p.project_id=?""",
            (pid, pid),
        )

        graph_nodes = []
        graph_ids = set()

        def band_x(index, total):
            if total <= 1:
                return 0.5
            return 0.14 + (0.72 * index / (total - 1))

        for i, row in enumerate(questions_df.itertuples()):
            qid_code = str(row.question_code).strip()
            graph_nodes.append({
                "id": qid_code, "name": str(row.question), "type": "q",
                "x": band_x(i, len(questions_df)), "y": 0.18, "r": 22,
            })
            graph_ids.add(qid_code)

        for i, row in enumerate(gaps_df.itertuples()):
            gid_code = str(row.gap_code).strip()
            graph_nodes.append({
                "id": gid_code, "name": str(row.statement), "type": "g",
                "x": band_x(i, len(gaps_df)), "y": 0.38, "r": 18,
            })
            graph_ids.add(gid_code)

        for i, p in enumerate(papers_with_pdfs):
            graph_nodes.append({
                "id": p["id"], "name": p["title"], "type": "p",
                "x": band_x(i, len(papers_with_pdfs)), "y": 0.62, "r": 17,
            })
            graph_ids.add(p["id"])

        valid_paper_ids = {p["id"] for p in papers_with_pdfs}
        edges = []

        for row in qg_df.itertuples():
            qc, gc = str(row.question_code).strip(), str(row.gap_code).strip()
            if qc in graph_ids and gc in graph_ids:
                edges.append([qc, gc])

        for row in gp_df.itertuples():
            gc, pc = str(row.gap_code).strip(), str(row.paper_code).strip()
            if gc in graph_ids and pc in graph_ids:
                edges.append([gc, pc])

        paper_filter_options = ["All papers (grouped evidence)"] + [p["id"] for p in papers_with_pdfs]
        focus_paper = st.selectbox("Graph evidence view", paper_filter_options, key="lrf_focus_paper")

        ev_rows = [
            (str(r["evidence_code"]).strip(), str(r["paper_code"]).strip())
            for _, r in evidence_df.iterrows()
            if str(r["paper_code"]).strip() in valid_paper_ids
        ]

        if focus_paper == "All papers (grouped evidence)":
            ev_counts = {}
            for _, pid_code in ev_rows:
                ev_counts[pid_code] = ev_counts.get(pid_code, 0) + 1

            paper_x_map = {n["id"]: n["x"] for n in graph_nodes if n["type"] == "p"}
            for pid_code, count in ev_counts.items():
                cluster_id = f"{pid_code} ({count})"
                graph_nodes.append({
                    "id": cluster_id,
                    "name": f"{count} evidence records linked to {pid_code}",
                    "type": "e",
                    "x": paper_x_map.get(pid_code, 0.5),
                    "y": 0.82,
                    "r": 14,
                })
                graph_ids.add(cluster_id)
                edges.append([pid_code, cluster_id])
        else:
            focused_ev = [(eid, pc) for eid, pc in ev_rows if pc == focus_paper]
            for i, (eid, pid_code) in enumerate(focused_ev):
                if eid not in graph_ids:
                    graph_nodes.append({
                        "id": eid,
                        "name": f"Evidence record {eid}",
                        "type": "e",
                        "x": band_x(i, len(focused_ev)),
                        "y": 0.82,
                        "r": 13,
                    })
                    graph_ids.add(eid)
                edges.append([pid_code, eid])

        payload = json.dumps({"nodes": graph_nodes, "edges": edges}).replace("</", "<\\/")

        html = r"""
        <div style="background:#090f17;border:1px solid #263747;border-radius:18px;overflow:hidden">
        <div style="padding:12px 16px;display:flex;justify-content:space-between;align-items:center;font:11px system-ui;color:#9eafc0"><span><b style="letter-spacing:.16em;color:#8edce4">FIELD MAP</b><br><span style="color:#dce7f1">Select a paper node to open its source below</span></span><span><button id="reset" style="background:#111d29;border:1px solid #334658;color:#dce7f1;border-radius:8px;padding:7px 10px;cursor:pointer">Recenter</button> <button id="pause" style="background:#111d29;border:1px solid #334658;color:#dce7f1;border-radius:8px;padding:7px 10px;cursor:pointer">Pause motion</button></span></div>
        <canvas id="field" style="width:100%;height:540px;display:block;cursor:grab"></canvas>
        <div style="padding:10px 16px;border-top:1px solid #1f2b39;font:11px system-ui;color:#9eafc0;display:flex;gap:13px;flex-wrap:wrap"><span style="color:#85dce4">● Question</span><span style="color:#e9bd7c">◆ Gap</span><span style="color:#c8a8ff">● Evidence</span><span style="color:#85c9a8">▰ Paper</span><span style="margin-left:auto">Drag · scroll to zoom · select a node</span></div></div>
        <script>
        (()=>{const D=__DATA__,c=document.getElementById('field'),x=c.getContext('2d');let W=900,H=540,d=1,t=0,z=1,ox=0,oy=0,pause=false,raf,drag=null,hover=null,selected='RQ01';const ns=D.nodes,es=D.edges,C={q:'#85dce4',g:'#e9bd7c',e:'#c8a8ff',p:'#85c9a8'};
        function P(n){return{x:ox+n.x*W*z,y:oy+n.y*H*z}}function size(){let r=c.getBoundingClientRect();d=Math.min(devicePixelRatio||1,2);W=r.width;H=540;c.width=W*d;c.height=H*d;x.setTransform(d,0,0,d,0,0);draw()}function hit(a,b){for(let n of [...ns].reverse()){let p=P(n);if(Math.hypot(a-p.x,b-p.y)<n.r+10)return n}return null}
        function draw(){x.clearRect(0,0,W,H);x.fillStyle='#090f17';x.fillRect(0,0,W,H);x.strokeStyle='rgba(117,151,180,.07)';for(let a=((ox%36)+36)%36;a<W;a+=36){x.beginPath();x.moveTo(a,0);x.lineTo(a,H);x.stroke()}for(let b=((oy%36)+36)%36;b<H;b+=36){x.beginPath();x.moveTo(0,b);x.lineTo(W,b);x.stroke()}x.save();x.strokeStyle='rgba(119,160,188,.12)';x.setLineDash([2,7]);[.22,.34,.45].forEach(r=>{x.beginPath();x.ellipse(.5*W,.48*H,r*W,r*H*.68,0,0,7);x.stroke()});x.restore();
        es.forEach((e,i)=>{let a=ns.find(n=>n.id===e[0]),b=ns.find(n=>n.id===e[1]);if(!a||b===undefined)return;let p=P(a),q=P(b),on=a.id===selected||b.id===selected,k=(i%2?1:-1)*Math.min(40,Math.abs(q.x-p.x)*.12);x.beginPath();x.moveTo(p.x,p.y);x.bezierCurveTo(p.x+k,p.y+(q.y-p.y)*.35,q.x-k,q.y-(q.y-p.y)*.35,q.x,q.y);x.strokeStyle=on?'rgba(129,213,222,.62)':'rgba(112,142,167,.24)';x.lineWidth=on?1.7:1;x.stroke();if(!pause&&on){let f=(t*.00013+i*.2)%1,u=1-f,px=u*u*u*p.x+3*u*u*f*(p.x+k)+3*u*f*f*(q.x-k)+f*f*f*q.x,py=u*u*u*p.y+3*u*u*f*(p.y+(q.y-p.y)*.35)+3*u*f*f*(q.y-(q.y-p.y)*.35)+f*f*f*q.y;x.beginPath();x.arc(px,py,2.3,0,7);x.fillStyle='#d7f8f7';x.fill()}});
        ns.forEach(n=>{let p=P(n),r=n.r+(!pause&&n.type==='g'?(Math.sin(t*.002+n.x*8)+1):0),on=n.id===selected||n.id===hover;x.save();if(on){x.beginPath();x.arc(p.x,p.y,r+10,0,7);x.strokeStyle=C[n.type];x.globalAlpha=.6;x.stroke();x.globalAlpha=1}x.fillStyle='#142331';x.strokeStyle=C[n.type];x.lineWidth=on?2:1.2;x.beginPath();if(n.type==='g'){x.moveTo(p.x,p.y-r);x.lineTo(p.x+r,p.y);x.lineTo(p.x,p.y+r);x.lineTo(p.x-r,p.y);x.closePath()}else if(n.type==='p'){x.roundRect(p.x-r,p.y-r,r*1.65,r*1.8,4)}else x.arc(p.x,p.y,r,0,7);x.fill();x.stroke();x.fillStyle='#f0f5f8';x.font='700 11px system-ui';x.textAlign='center';x.textBaseline='top';x.fillText(n.id.length>12?n.id.slice(0,11)+'…':n.id,p.x,p.y+r+8);if(n.id===selected){x.fillStyle='#aebdcc';x.font='11px system-ui';let s=n.name||n.id;x.fillText(s.length>32?s.slice(0,30)+'…':s,p.x,p.y+r+22)}x.restore()});if(!pause){t+=16;raf=requestAnimationFrame(draw)}}
        function restart(){cancelAnimationFrame(raf);draw()}function xy(e){let r=c.getBoundingClientRect();return{x:e.clientX-r.left,y:e.clientY-r.top}}c.addEventListener('pointerdown',e=>{let p=xy(e);drag={p,ox,oy,n:hit(p.x,p.y),m:false};c.setPointerCapture(e.pointerId)});c.addEventListener('pointermove',e=>{let p=xy(e);if(drag){let dx=p.x-drag.p.x,dy=p.y-drag.p.y;if(Math.abs(dx)+Math.abs(dy)>4)drag.m=true;if(!drag.n){ox=drag.ox+dx;oy=drag.oy+dy}}else{let n=hit(p.x,p.y);hover=n?n.id:null;c.style.cursor=n?'pointer':'grab'}restart()});c.addEventListener('pointerup',()=>{if(drag&&!drag.m&&drag.n){selected=drag.n.id;parent.postMessage({type:'streamlit:setComponentValue',value:selected},'*')}drag=null;restart()});c.addEventListener('wheel',e=>{e.preventDefault();let old=z;z=Math.max(.7,Math.min(1.6,z*(e.deltaY<0?1.07:.93)));let p=xy(e);ox=p.x-(p.x-ox)*z/old;oy=p.y-(p.y-oy)*z/old;restart()},{passive:false});document.getElementById('reset').onclick=()=>{z=1;ox=oy=0;restart()};document.getElementById('pause').onclick=e=>{pause=!pause;e.target.textContent=pause?'Resume motion':'Pause motion';restart()};window.addEventListener('resize',size);size();restart()})();
        </script>
        """.replace("__DATA__", payload)

        components.html(html, height=630, scrolling=False)

        st.markdown("## Research workbench")
        left, right = st.columns([1.1, 1], gap="large")
        with left:
            st.markdown('<div class="panel"><div class="label">Source library</div><h3>Read the original paper</h3><div class="muted">Select a record from the existing local database. Its matching PDF opens below.</div></div>', unsafe_allow_html=True)
            opts = {f'{p["id"]} — {p["title"]}': p for p in papers_with_pdfs}
            if opts:
                label = st.selectbox("Paper", list(opts.keys()))
                p = opts[label]
                if p["pdf"] and p["pdf"].exists():
                    try:
                        b = p["pdf"].read_bytes()
                        if b.startswith(b"%PDF-"):
                            st.caption(p["pdf"].name)
                            pdf_viewer(input=b, width="100%", height=700)
                            st.download_button("Download this PDF", data=b, file_name=p["pdf"].name, mime="application/pdf", key="pdf_" + p["id"])
                        else:
                            st.error("The matched file is not a valid PDF.")
                    except OSError as e:
                        st.error(f"Could not read the PDF: {e}")
                else:
                    st.warning(f"No PDF matched paper ID {p['id']}.")
            else:
                st.info("No paper records were loaded.")

        with right:
            st.markdown('<div class="panel"><div class="label">Context inspector</div><h3>Research relationships</h3><div class="muted">Paper titles use the existing database. Evidence-to-paper lines are drawn only from explicit evidence records.</div></div>', unsafe_allow_html=True)
            st.markdown("### Module boundaries")
            st.write("• Reads live paper and evidence records from `data/ros.db` for the active project.")
            st.write("• Matches PDFs dynamically from the existing `papers/` folder.")
            st.write("• Evidence-to-paper links represent actual traceability records.")


elif page == "Export / Backup":
    st.subheader("Export and local backup")
    if need_project():
        for table in ["projects", "papers", "evidence", "analyses", "gaps", "questions", "question_gaps", "gap_papers"]:
            if table == "projects":
                df = q("SELECT * FROM projects WHERE id=?", (pid,))
            elif table in ["question_gaps", "gap_papers"]:
                if table == "question_gaps":
                    df = q(
                        """SELECT q.question_code,g.gap_code FROM question_gaps qg
                            JOIN questions q ON q.id=qg.question_id JOIN gaps g ON g.id=qg.gap_id
                            WHERE q.project_id=? AND g.project_id=?""",
                        (pid, pid),
                    )
                else:
                    df = q(
                        """SELECT g.gap_code,p.paper_code,gp.relationship_note FROM gap_papers gp
                            JOIN gaps g ON g.id=gp.gap_id JOIN papers p ON p.id=gp.paper_id
                            WHERE g.project_id=? AND p.project_id=?""",
                        (pid, pid),
                    )
            else:
                df = q(f"SELECT * FROM {table} WHERE project_id=?", (pid,))
            st.download_button(
                f"Download {table}.csv",
                df.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"{table}_ROS_project_{pid}.csv",
                mime="text/csv",
                key=f"export_{table}",
            )

    def create_database_backup():
        # Portable export for both local SQLite and cloud PostgreSQL deployments.
        tables = ["projects", "users", "papers", "evidence", "analyses", "gaps", "questions", "question_gaps", "gap_papers", "chapters", "app_settings", "password_reset_otps"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for table in tables:
                try:
                    frame = q(f"SELECT * FROM {table}")
                    archive.writestr(f"{table}.csv", frame.to_csv(index=False))
                except Exception:
                    continue
        return buf.getvalue()

    st.divider()
    st.download_button(
        "Download current SQLite database backup",
        data=create_database_backup(),
        file_name="ros_data_backup.zip",
        mime="application/zip",
        key="download_current_database_backup",
    )
    st.warning("Download a fresh CSV archive backup regularly. Keep this backup private because it contains account and research records.")


elif page == "🛡️ Admin Registry":
    render_admin_registry(current_user)
elif page == "Manuscript Workspace":
    if need_project():
        with conn() as c:
            render_manuscript_workspace(c, pid, current_user)