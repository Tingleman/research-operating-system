import hashlib
import json
import secrets
import sqlite3
from db_compat import cloud_enabled, connect as cloud_connect, IntegrityError, read_df
import time
import urllib.request
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).parent
DB = ROOT / "data" / "ros.db"
ADMIN_CALLSIGN = "ROS-Admin"


def _conn():
    if cloud_enabled():
        return cloud_connect()
    c = sqlite3.connect(DB)
    c.execute("PRAGMA foreign_keys=ON")
    return c


def _q(sql, args=()):
    with _conn() as c:
        return read_df(c, sql, params=args)


def _run(sql, args=()):
    with _conn() as c:
        c.execute(sql, args)


def hash_password(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()


def is_valid_email(addr: str) -> bool:
    addr = addr.strip()
    return "@" in addr and "." in addr.split("@")[-1] and " " not in addr


def is_admin(username: str) -> bool:
    return username == ADMIN_CALLSIGN


def verify_user_password(username: str, pw: str) -> bool:
    df = _q("SELECT password_hash FROM users WHERE username=?", (username,))
    if df.empty:
        return False
    return str(df.iloc[0]["password_hash"]) == hash_password(pw)


def get_user_email(username: str) -> str:
    df = _q("SELECT email FROM users WHERE username=?", (username,))
    if df.empty:
        return ""
    return str(df.iloc[0]["email"] or "").strip()


def send_otp_email(recipient_email: str, username: str, otp_code: str):
    """Send a 6-digit recovery OTP via Google Apps Script HTTPS webhook."""
    try:
        gmail_cfg = st.secrets["gmail"]
        webhook_url = str(gmail_cfg["webhook_url"]).strip()
        webhook_token = str(gmail_cfg["webhook_token"]).strip()
    except Exception:
        return False, "Gmail webhook is not configured. Add [gmail] webhook_url and webhook_token to .streamlit/secrets.toml."

    payload = json.dumps({
        "token": webhook_token,
        "to": recipient_email,
        "username": username,
        "otp": otp_code,
    }).encode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", errors="ignore").strip()
            if resp.status == 200 and body == "OK":
                return True, "Verification code sent."
            return False, f"Webhook returned unexpected response: {body}"
    except Exception as exc:
        return False, f"Could not send email via HTTPS webhook: {exc}"


def issue_recovery_otp(username: str, entered_email: str):
    df = _q("SELECT email FROM users WHERE username=?", (username,))
    if df.empty:
        return False, "No investigator account found with that Researcher Callsign."
    saved_email = str(df.iloc[0]["email"] or "").strip().lower()
    if not saved_email:
        return False, "No recovery Gmail is linked to this account yet. Sign in and add one under Sidebar → Recovery Gmail."
    if saved_email != entered_email.strip().lower():
        return False, "The Gmail address does not match the one registered to this Researcher Callsign."

    otp_code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = time.time() + 600  # 10 minutes
    ok, msg = send_otp_email(saved_email, username, otp_code)
    if not ok:
        return False, msg

    _run(
        """INSERT INTO password_reset_otps(username, otp_hash, expires_at)
           VALUES(?, ?, ?)
           ON CONFLICT(username) DO UPDATE SET otp_hash=excluded.otp_hash, expires_at=excluded.expires_at""",
        (username, hash_password(otp_code), expires_at),
    )
    return True, "A 6-digit verification code has been sent to your registered Gmail (valid for 10 minutes)."


def verify_and_reset_passkey(username: str, otp_code: str, new_passkey: str):
    df = _q("SELECT otp_hash, expires_at FROM password_reset_otps WHERE username=?", (username,))
    if df.empty:
        return False, "No active recovery request found for this Researcher Callsign. Request a new code first."

    rec = df.iloc[0]
    if time.time() > float(rec["expires_at"]):
        _run("DELETE FROM password_reset_otps WHERE username=?", (username,))
        return False, "This verification code has expired. Please request a new code."

    if str(rec["otp_hash"]) != hash_password(otp_code.strip()):
        return False, "Incorrect verification code."

    _run("UPDATE users SET password_hash=? WHERE username=?", (hash_password(new_passkey), username))
    _run("DELETE FROM password_reset_otps WHERE username=?", (username,))
    return True, "Vault Passkey reset successfully. Switch to 'Resume Inquiry' to unlock your workspace."


def render_auth_gate() -> str:
    """Render the ROS Access Terminal if not signed in; return active callsign when authenticated."""
    if "ros_user" not in st.session_state:
        st.session_state["ros_user"] = None

    if st.session_state["ros_user"] is not None:
        return st.session_state["ros_user"]

    _, auth_col, _ = st.columns([1, 1.6, 1])
    with auth_col:
        st.markdown(
            """
            <div style="text-align:center; margin-bottom:1.2rem;">
                <div style="color:#83dce4; font-size:0.75rem; font-weight:700; letter-spacing:0.18em; text-transform:uppercase;">
                    ROS Access Terminal
                </div>
                <div style="color:#edf3f8; font-size:1.5rem; font-weight:700; margin-top:0.2rem;">
                    Verify Investigator Credentials
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        tab_return, tab_new, tab_recover = st.tabs(["🔑 Resume Inquiry", "✨ Open New Desk", "🔄 Recover Passkey"])

        with tab_return:
            st.caption("Returning investigators: enter your callsign and vault passkey to unlock your workspace.")
            with st.form("ros_login_form"):
                callsign = st.text_input("Researcher Callsign", placeholder="e.g., dr.sharma")
                passkey = st.text_input("Vault Passkey", type="password")
                unlock_btn = st.form_submit_button("Unlock Workspace", use_container_width=True)
            if unlock_btn:
                if verify_user_password(callsign.strip(), passkey):
                    st.session_state["ros_user"] = callsign.strip()
                    st.rerun()
                else:
                    st.error("Unrecognized Researcher Callsign or Vault Passkey.")

        with tab_new:
            st.caption("New investigators: commission your credentials. Your Vault Passkey also guards record deletions and project restores.")
            with st.form("ros_register_form"):
                new_callsign = st.text_input("Choose Researcher Callsign", placeholder="e.g., lead_analyst")
                new_email = st.text_input("Recovery Gmail Address", placeholder="e.g., researcher@gmail.com")
                pk1 = st.text_input("Create Vault Passkey", type="password")
                pk2 = st.text_input("Confirm Vault Passkey", type="password")
                commission_btn = st.form_submit_button("Commission Desk & Enter", use_container_width=True)
            if commission_btn:
                if not new_callsign.strip():
                    st.error("Researcher Callsign is required.")
                elif not is_valid_email(new_email):
                    st.error("Please enter a valid Recovery Gmail Address.")
                elif len(pk1) < 4:
                    st.error("Vault Passkey must be at least 4 characters.")
                elif pk1 != pk2:
                    st.error("Vault Passkeys do not match.")
                else:
                    try:
                        _run(
                            "INSERT INTO users(username, password_hash, email) VALUES(?, ?, ?)",
                            (new_callsign.strip(), hash_password(pk1), new_email.strip().lower()),
                        )
                        st.session_state["ros_user"] = new_callsign.strip()
                        st.success("Investigator desk commissioned.")
                        st.rerun()
                    except IntegrityError:
                        st.error("That Researcher Callsign is already registered. Switch to 'Resume Inquiry' to unlock your desk.")

        with tab_recover:
            st.caption("Forgot your Vault Passkey? Verify your registered Gmail address with a 6-digit one-time code.")
            with st.form("ros_otp_request_form"):
                rec_callsign = st.text_input("Researcher Callsign", key="rec_req_user")
                rec_email = st.text_input("Registered Gmail Address", placeholder="e.g., researcher@gmail.com", key="rec_req_email")
                send_code_btn = st.form_submit_button("Send 6-Digit Verification Code", use_container_width=True)
            if send_code_btn:
                if not rec_callsign.strip() or not rec_email.strip():
                    st.error("Both Researcher Callsign and Registered Gmail Address are required.")
                else:
                    ok, msg = issue_recovery_otp(rec_callsign.strip(), rec_email.strip())
                    if ok:
                        st.session_state["otp_target_user"] = rec_callsign.strip()
                        st.success(msg)
                    else:
                        st.error(msg)

            st.divider()
            st.caption("Step 2: Enter the verification code sent to your Gmail and set a new Vault Passkey.")
            with st.form("ros_otp_verify_form"):
                ver_callsign = st.text_input(
                    "Researcher Callsign",
                    value=st.session_state.get("otp_target_user", ""),
                    key="rec_ver_user",
                )
                ver_code = st.text_input("6-Digit Verification Code", placeholder="123456", max_chars=6)
                new_pk1 = st.text_input("New Vault Passkey", type="password")
                new_pk2 = st.text_input("Confirm New Vault Passkey", type="password")
                reset_btn = st.form_submit_button("Verify Code & Reset Passkey", use_container_width=True)
            if reset_btn:
                if not ver_callsign.strip() or not ver_code.strip():
                    st.error("Researcher Callsign and verification code are required.")
                elif len(new_pk1) < 4:
                    st.error("New Vault Passkey must be at least 4 characters.")
                elif new_pk1 != new_pk2:
                    st.error("New Vault Passkeys do not match.")
                else:
                    ok, msg = verify_and_reset_passkey(ver_callsign.strip(), ver_code.strip(), new_pk1)
                    if ok:
                        st.session_state.pop("otp_target_user", None)
                        st.success(msg)
                    else:
                        st.error(msg)
    st.stop()


def render_sidebar_account_controls(current_user: str):
    """Render signed-in badge, logout, Change Vault Passkey, and Recovery Gmail in the sidebar."""
    st.divider()
    st.caption(f"Signed in as **{current_user}**")
    if st.button("🚪 Log Out", use_container_width=True, key="sidebar_logout_btn"):
        st.session_state["ros_user"] = None
        st.rerun()

    with st.expander("🔑 Change Vault Passkey", expanded=False):
        with st.form("sidebar_change_pw"):
            cur_pw = st.text_input("Current Vault Passkey", type="password")
            n_pw1 = st.text_input("New Vault Passkey", type="password")
            n_pw2 = st.text_input("Confirm new Vault Passkey", type="password")
            upd_pw = st.form_submit_button("Update Vault Passkey")
        if upd_pw:
            if not verify_user_password(current_user, cur_pw):
                st.error("Current Vault Passkey is incorrect.")
            elif len(n_pw1) < 4:
                st.error("New Vault Passkey must be at least 4 characters.")
            elif n_pw1 != n_pw2:
                st.error("New Vault Passkeys do not match.")
            else:
                _run("UPDATE users SET password_hash=? WHERE username=?", (hash_password(n_pw1), current_user))
                st.success("Vault Passkey updated.")

    linked_email = get_user_email(current_user)
    with st.expander("📧 Recovery Gmail", expanded=(not linked_email)):
        if linked_email:
            st.caption(f"Current: **{linked_email}**")
        else:
            st.caption("No recovery Gmail linked yet. Add one to enable Forgot Passkey.")
        with st.form("sidebar_update_email"):
            upd_email = st.text_input("Recovery Gmail Address", value=linked_email, placeholder="e.g., researcher@gmail.com")
            confirm_pw_email = st.text_input("Confirm with Vault Passkey", type="password")
            save_email_btn = st.form_submit_button("Save Recovery Gmail")
        if save_email_btn:
            if not is_valid_email(upd_email):
                st.error("Please enter a valid Gmail address.")
            elif not verify_user_password(current_user, confirm_pw_email):
                st.error("Incorrect Vault Passkey.")
            else:
                _run("UPDATE users SET email=? WHERE username=?", (upd_email.strip().lower(), current_user))
                st.success("Recovery Gmail saved.")
                st.rerun()


def render_admin_registry(current_user: str):
    """Admin-only Investigator Registry for monitoring accounts and cleaning up test accounts."""
    if not is_admin(current_user):
        st.error("Access restricted to the ROS-Admin account.")
        return

    st.subheader("🛡️ Admin — Investigator Registry")
    st.caption("Monitor registered Researcher Callsigns, project counts, and safely remove test accounts.")

    users_df = _q(
        """SELECT u.username AS 'Researcher Callsign',
                  COALESCE(NULLIF(u.email, ''), '—') AS 'Recovery Gmail',
                  COUNT(CASE WHEN COALESCE(p.is_deleted, 0)=0 AND p.id IS NOT NULL THEN 1 END) AS 'Active Projects',
                  COUNT(CASE WHEN COALESCE(p.is_deleted, 0)=1 THEN 1 END) AS 'Trashed Projects',
                  u.created_at AS 'Commissioned At'
           FROM users u
           LEFT JOIN projects p ON p.owner_username = u.username
           GROUP BY u.id
           ORDER BY u.id ASC"""
    )

    m1, m2, m3 = st.columns(3)
    m1.metric("Registered Investigators", len(users_df))
    m2.metric("Total Active Projects", int(users_df["Active Projects"].sum()) if not users_df.empty else 0)
    m3.metric("Total Trashed Projects", int(users_df["Trashed Projects"].sum()) if not users_df.empty else 0)

    st.divider()
    st.markdown("### Registered Accounts")
    st.dataframe(users_df, use_container_width=True, hide_index=True)

    st.divider()
    st.markdown("### 🗑️ Remove Test Account (Vault Passkey Protected)")
    removable = [u for u in users_df["Researcher Callsign"].tolist() if u != ADMIN_CALLSIGN]

    if not removable:
        st.info("No other investigator accounts exist to remove.")
        return

    target_user = st.selectbox("Select an investigator account to remove", removable, key="admin_del_user_select")
    target_row = users_df[users_df["Researcher Callsign"] == target_user].iloc[0]
    proj_total = int(target_row["Active Projects"]) + int(target_row["Trashed Projects"])

    st.warning(
        f"Removing **{target_user}** will permanently delete their account and **{proj_total}** owned project(s) "
        f"(along with all papers, evidence, gaps, and questions inside those projects). `ROS-Admin` and `ROS-001` are untouched."
    )

    with st.form("admin_delete_user_form"):
        confirm_del = st.checkbox(f"I confirm I want to permanently remove investigator '{target_user}'")
        admin_pw = st.text_input("Enter ROS-Admin Vault Passkey", type="password")
        do_del = st.form_submit_button("Permanently Remove Account")

    if do_del:
        if not confirm_del:
            st.error("Please check the confirmation box first.")
        elif not verify_user_password(current_user, admin_pw):
            st.error("Incorrect ROS-Admin Vault Passkey. Account was not removed.")
        else:
            _run("DELETE FROM projects WHERE owner_username=?", (target_user,))
            _run("DELETE FROM password_reset_otps WHERE username=?", (target_user,))
            _run("DELETE FROM users WHERE username=?", (target_user,))
            st.success(f"Removed investigator '{target_user}' and their {proj_total} project(s).")
            st.rerun()