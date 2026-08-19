"""
Sales Navigator Lead Extractor — a Streamlit app.

Drop saved Sales Navigator HTML pages (lead lists or search results),
or a ZIP archive of them, and get back a deduplicated CSV with name,
title, company, location, and Sales Nav URL for each lead.
"""
import html
import io
import re
import zipfile
from datetime import datetime

import pandas as pd
import streamlit as st


# ────────────────────────────────────────────────────────────
# Parser
# ────────────────────────────────────────────────────────────
# Sales Nav HTML may have quoted ("foo") or unquoted (foo) attribute
# values — SingleFile's "compress" option strips quotes. Match both.
def _anon(value: str) -> str:
    return rf'data-anonymize=(?:"{value}"|{value}(?=[\s>]))'


# Find each person-name attribute and capture the inner text (allowing
# an optional nested tag like <span> that wraps the name).
NAME_FIND_RE = re.compile(
    rf'{_anon("person-name")}[^>]*>(?:\s*<[^>]+>)?\s*([^<]+?)\s*<'
)
# Title: "job-title" on lead-list pages, "title" on search-results pages.
TITLE_RE = re.compile(
    rf'(?:{_anon("job-title")}|{_anon("title")})[^>]*>\s*([^<]+?)\s*<'
)
COMPANY_RE = re.compile(rf'{_anon("company-name")}[^>]*>\s*([^<]+?)\s*<')
EXTRA_COMPANIES_RE = re.compile(
    rf'{_anon("company-name")}[^>]*>[^<]*</span>\s*\(\+(\d+)\)'
)
LOCATION_RE = re.compile(rf'{_anon("location")}[^>]*>\s*([^<]+?)\s*<')
SALES_ID_RE = re.compile(r'/sales/lead/([^,\s>"?&]+)')
# The note text a user typed on a lead (lead-list pages only), e.g. "Automated".
NOTE_RE = re.compile(r'list-entity-notes__preview-text[^>]*>(.*?)</div>', re.S)
TAG_RE = re.compile(r'<[^>]+>')


def _extract_note(row_html: str) -> str:
    """Return the note text for a lead's row, or '' if none."""
    m = NOTE_RE.search(row_html)
    if not m:
        return ""
    text = TAG_RE.sub(" ", m.group(1))
    return html.unescape(re.sub(r"\s+", " ", text)).strip()


def _find_nearest_sales_id(doc: str, pos: int, window: int = 600) -> str:
    """Return the /sales/lead/ ID closest to `pos` within ±window chars.

    Search-results pages put the href on the parent <a> (before person-name);
    lead-list pages put it on the same <a> (after person-name). Either way
    the nearest ID to the name attribute is the right one.
    """
    start = max(0, pos - window)
    end = min(len(doc), pos + window)
    matches = [
        (m.start(), m.group(1)) for m in SALES_ID_RE.finditer(doc, start, end)
    ]
    if not matches:
        return ""
    return min(matches, key=lambda x: abs(x[0] - pos))[1]


def parse_sales_nav_html(doc: str) -> list[dict]:
    """Extract leads from a saved Sales Navigator page."""
    positions = list(NAME_FIND_RE.finditer(doc))

    # Pass 1: keep only person-name matches that are real leads (have a Sales
    # Nav ID and a Title nearby). This drops note-author name spans and
    # activity-feed teasers that share the person-name attribute.
    kept = []  # (match, chunk, sn_id, title_match)
    for i, m in enumerate(positions):
        end_pos = (
            positions[i + 1].start() if i + 1 < len(positions) else len(doc)
        )
        chunk = doc[m.end():end_pos]
        sn_id = _find_nearest_sales_id(doc, m.start())
        title_m = TITLE_RE.search(chunk)
        if not (sn_id and title_m):
            continue
        kept.append((m, chunk, sn_id, title_m))

    # Pass 2: build each lead. A lead's note lives in its row's notes cell,
    # which sits *after* the note-author name span — so scope the note search
    # to the span from this lead to the NEXT lead (the full row).
    leads = []
    for j, (m, chunk, sn_id, title_m) in enumerate(kept):
        next_lead_pos = (
            kept[j + 1][0].start() if j + 1 < len(kept) else len(doc)
        )
        row_html = doc[m.start():next_lead_pos]

        company_m = COMPANY_RE.search(chunk)
        extra_m = EXTRA_COMPANIES_RE.search(chunk)
        location_m = LOCATION_RE.search(chunk)

        company = html.unescape(company_m.group(1)).strip() if company_m else ""
        # "(+N)" means the person has N *other* current companies that Sales Nav
        # doesn't show. Keep Company clean and surface the count separately so
        # you can spot people whose displayed company may not be the one you
        # searched for (open their profile link to check those few).
        other_companies = int(extra_m.group(1)) if extra_m else 0

        leads.append(
            {
                "Name": html.unescape(m.group(1)).strip(),
                "Title": html.unescape(title_m.group(1)).strip(),
                "Company": company,
                "Other Companies": other_companies,
                "Location": (
                    html.unescape(location_m.group(1)).strip()
                    if location_m
                    else ""
                ),
                "Notes": _extract_note(row_html),
                # The /sales/lead/<ID> string is the same obfuscated member ID
                # that /in/<ID> redirects to the person's real public profile.
                # So this is a working public-profile link, buildable in bulk.
                "LinkedIn Profile URL": f"https://www.linkedin.com/in/{sn_id}",
                "Sales Nav URL": f"https://www.linkedin.com/sales/lead/{sn_id}",
                "Sales Nav ID": sn_id,
            }
        )
    return leads


def dedupe(leads: list[dict]) -> list[dict]:
    """Drop duplicates; key on Sales Nav ID, fall back to Name|Company."""
    seen, out = set(), []
    for lead in leads:
        key = lead["Sales Nav ID"] or f'{lead["Name"]}|{lead["Company"]}'
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(lead)
    return out


# ────────────────────────────────────────────────────────────
# Batch helpers
# ────────────────────────────────────────────────────────────
ACCEPTED_EXTENSIONS = (".html", ".htm", ".txt")


def expand_upload(upload) -> list[tuple[str, str]]:
    """Return a list of (filename, html_content) pairs from one upload.

    Plain .html/.htm/.txt files pass through directly. ZIP archives are
    expanded — every HTML/TXT file inside is returned as its own entry.
    """
    name = upload.name
    raw = upload.read()

    if name.lower().endswith(".zip"):
        out = []
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    if not info.filename.lower().endswith(ACCEPTED_EXTENSIONS):
                        continue
                    with z.open(info) as zf:
                        try:
                            content = zf.read().decode("utf-8", errors="replace")
                        except Exception as e:
                            st.warning(
                                f"Couldn't read `{info.filename}` inside `{name}`: {e}"
                            )
                            continue
                        out.append((info.filename, content))
        except zipfile.BadZipFile:
            st.error(f"`{name}` is not a valid ZIP file — skipped.")
        return out

    # Plain file
    try:
        return [(name, raw.decode("utf-8", errors="replace"))]
    except Exception as e:
        st.warning(f"Couldn't read `{name}`: {e}")
        return []


# ────────────────────────────────────────────────────────────
# Streamlit UI
# ────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Sales Nav Lead Extractor",
    page_icon="📋",
    layout="wide",
)
st.title("Sales Navigator Lead Extractor")


# ────────────────────────────────────────────────────────────
# Password gate
# ────────────────────────────────────────────────────────────
def _check_password() -> bool:
    """Gate access behind a password stored in st.secrets['password']."""
    if st.session_state.get("password_correct"):
        return True

    try:
        expected = st.secrets["password"]
    except (KeyError, FileNotFoundError):
        st.error(
            "🔒 Password gate is enabled but no `password` is set in Streamlit "
            "Secrets. Go to your app's **Settings → Secrets** and add a line "
            'like `password = "your-password-here"`, then save.'
        )
        return False

    with st.form("auth_form", clear_on_submit=True):
        pwd = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")

    if submitted:
        if pwd == expected:
            st.session_state["password_correct"] = True
            st.rerun()
        else:
            st.error("Incorrect password.")

    return False


if not _check_password():
    st.stop()


# ────────────────────────────────────────────────────────────
# Main UI (only shown once authenticated)
# ────────────────────────────────────────────────────────────
st.markdown(
    "Drop saved Sales Navigator pages below (lead lists or search results, "
    "`.html` or `.txt`) **or a ZIP archive of them**. Get a deduplicated CSV "
    "with name, title, company, location, a **working LinkedIn profile link**, "
    "and the Sales Nav URL.\n\n"
    "The **Other Companies** column shows how many *additional* current "
    "companies a person has that Sales Nav doesn't display — if it's above 0, "
    "the shown company may not be the one you searched for, so open their "
    "profile link to verify those few."
)

uploads = st.file_uploader(
    "Upload one or more files (or a ZIP)",
    type=["html", "htm", "txt", "zip"],
    accept_multiple_files=True,
    help=(
        "Drag in any number of HTML/TXT files at once, or wrap them in a "
        "ZIP archive and upload that single ZIP. All extracted leads are "
        "merged and deduplicated by Sales Nav ID."
    ),
)

if uploads:
    # Step 1: expand uploads (handle ZIPs)
    files_to_process: list[tuple[str, str]] = []
    for u in uploads:
        files_to_process.extend(expand_upload(u))

    if not files_to_process:
        st.error("No usable files found in the upload(s).")
        st.stop()

    # Step 2: parse each file with progress + per-file error isolation
    all_leads = []
    per_file: dict[str, int] = {}
    progress = st.progress(0.0, text=f"Processing 0/{len(files_to_process)} files…")

    for idx, (fname, doc) in enumerate(files_to_process, 1):
        try:
            rows = parse_sales_nav_html(doc)
            per_file[fname] = len(rows)
            all_leads.extend(rows)
        except Exception as e:
            per_file[fname] = 0
            st.warning(f"Couldn't parse `{fname}`: {e}")
        progress.progress(
            idx / len(files_to_process),
            text=f"Processed {idx}/{len(files_to_process)} files",
        )
    progress.empty()

    deduped = dedupe(all_leads)

    # Sort so multi-company people (the ones needing enrichment) come first.
    deduped.sort(key=lambda l: l.get("Other Companies", 0), reverse=True)

    flagged = [l for l in deduped if l.get("Other Companies", 0) > 0]

    # Step 3: summary metrics
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Files processed", len(files_to_process))
    c2.metric("Raw entries", len(all_leads))
    c3.metric("Unique leads", len(deduped))
    c4.metric("Multi-company", len(flagged))

    with st.expander("Per-file breakdown"):
        for fname, count in per_file.items():
            icon = "✅" if count > 0 else "⚠️"
            st.write(f"{icon} `{fname}` → **{count}** leads")

    # Step 4: results + CSV download
    if deduped:
        df = pd.DataFrame(deduped)
        st.dataframe(df, use_container_width=True, height=600)

        csv = df.to_csv(index=False).encode("utf-8")
        stamp = datetime.now().strftime("%Y%m%d-%H%M")

        col_a, col_b = st.columns(2)
        with col_a:
            st.download_button(
                label=f"⬇ Download full CSV ({len(deduped)} leads)",
                data=csv,
                file_name=f"salesnav-leads-{stamp}.csv",
                mime="text/csv",
                type="primary",
            )

        # Enrichment hand-off: just the profile URLs of the multi-company
        # people, one per line — feed this into the local enrich.js script
        # to pull every company + title + date range for them.
        with col_b:
            if flagged:
                url_list = "\n".join(l["LinkedIn Profile URL"] for l in flagged)
                st.download_button(
                    label=f"⬇ Download enrichment URLs ({len(flagged)} to check)",
                    data=url_list.encode("utf-8"),
                    file_name=f"enrich-urls-{stamp}.txt",
                    mime="text/plain",
                    help=(
                        "Profile URLs of people with more than one current "
                        "company. Feed this file to the local enrich.js "
                        "script to pull their full company history."
                    ),
                )
            else:
                st.caption("No multi-company people — nothing to enrich. 🎉")
    else:
        st.warning(
            "No leads found in any file. Make sure each page was saved "
            "*after* it finished loading, and that **'save raw page'** is "
            "OFF in SingleFile."
        )
else:
    st.info(
        "Drop one or more Sales Nav HTML files above (or a ZIP archive) "
        "to get started."
    )
