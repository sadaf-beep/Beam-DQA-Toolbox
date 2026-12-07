"""
Link-checking engine — pure Python, no UI dependency.

Kept separate from the Flet view so the checking logic can be tested and
reused on its own.
"""

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
import requests
from requests.adapters import HTTPAdapter

from tools.common.data import ROW_COL, Columns, clean

WORKERS = 20
TIMEOUT = 10
USER_AGENT = "Mozilla/5.0 (compatible; LinkChecker/2.0)"

# Confirmed-dead responses — the resource is actually gone.
CONFIRMED_BROKEN_CODES = (404, 410)
# Transient responses worth one retry before judging them at all.
RETRYABLE_CODES = (429, 503)
# Label for links a stopped run never reached — contains "REVIEW" so they
# land in the review output instead of silently passing.
NOT_CHECKED = "REVIEW - not checked (run stopped)"


def new_session(pool_size: int = WORKERS) -> requests.Session:
    """A shared, connection-pooled Session — reused across every request in a run."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def new_executor(max_workers: int = WORKERS) -> ThreadPoolExecutor:
    """One executor shared across ALL files in a run, so total concurrent
    requests stays capped at max_workers regardless of how many files are
    being checked at once."""
    return ThreadPoolExecutor(max_workers=max_workers)


def _retry_delay(response, default: float = 2.0, cap: float = 5.0) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), cap)
        except ValueError:
            pass
    return default


def _classify(code: int):
    """Maps a status code to (label, is_broken).

    Only a confirmed-dead response counts as BROKEN. Everything else that
    isn't a clean success is REVIEW — the link might be fine (rate-limited,
    needs login, a flaky server error) but we can't be confident it's dead.
    """
    if code == 403:
        return ("OK (403 - blocked bot)", False)
    if 200 <= code < 400:
        return (f"OK ({code})", False)
    if code in CONFIRMED_BROKEN_CODES:
        return (f"BROKEN ({code})", True)
    return (f"REVIEW ({code})", False)


_FILE_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|zip|jpe?g|png|gif|webp|txt)$", re.IGNORECASE)


def _looks_like_address(text: str) -> bool:
    """For text with no http:// — is it something like "www.site.com/x" rather
    than a file name ("manual.pdf") or a stray word?"""
    if re.search(r"\s", text):
        return False
    host = text.split("/", 1)[0]
    return "." in host and not _FILE_EXT.search(host) and not host.startswith(".")


def check_url(session: requests.Session, url: str, timeout: int = TIMEOUT):
    """Returns (status_label, is_broken). Tries HEAD first (cheaper), falls
    back to GET if the server rejects HEAD or the HEAD request itself fails.
    A 429/503 (rate-limited / temporarily unavailable) gets one retry after
    a short backoff before being judged, since those are about our request
    volume or a momentary blip, not about whether the link is dead."""
    if not isinstance(url, str) or not url.strip():
        return ("--", False)

    url = url.strip()
    low = url.lower()
    if low.startswith("data:"):
        return ("OK (embedded image)", False)
    if low.startswith("file:"):
        return ("BROKEN - Not a web link (file on someone's computer)", True)
    if low.startswith("ftp://"):
        return ("REVIEW - FTP link, check by hand", False)
    if url.startswith("//"):
        url = "https:" + url
    elif not low.startswith(("http://", "https://")):
        if not _looks_like_address(url):
            return ("BROKEN - Not a valid web address", True)
        url = "https://" + url

    headers = {"User-Agent": USER_AGENT}

    try:
        try:
            r = session.head(url, timeout=timeout, allow_redirects=True, headers=headers)
            if r.status_code in (405, 501):
                r = session.get(url, timeout=timeout, allow_redirects=True,
                                 headers=headers, stream=True)
                r.close()
        except requests.exceptions.RequestException:
            r = session.get(url, timeout=timeout, allow_redirects=True,
                             headers=headers, stream=True)
            r.close()

        if r.status_code in RETRYABLE_CODES:
            time.sleep(_retry_delay(r))
            try:
                r = session.get(url, timeout=timeout, allow_redirects=True,
                                 headers=headers, stream=True)
                r.close()
            except requests.exceptions.RequestException:
                pass

        return _classify(r.status_code)

    except requests.exceptions.ConnectionError:
        return ("BROKEN - Cannot connect", True)
    except requests.exceptions.Timeout:
        return ("BROKEN - Timed out", True)
    except requests.exceptions.RequestException as e:
        return (f"BROKEN - {str(e)[:40]}", True)
    except Exception:
        # Text that isn't a web address at all (e.g. a bare file name) can make
        # the request library raise its own errors. One bad cell must never
        # stop the whole run.
        return ("BROKEN - Not a valid web address", True)


def load_df(path: str) -> pd.DataFrame:
    """Load CSV or Excel, trying multiple encodings for CSV."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        for enc in ["utf-8", "latin-1", "cp1252", "iso-8859-1"]:
            try:
                return pd.read_csv(path, encoding=enc)
            except UnicodeDecodeError:
                continue
        raise ValueError("Could not read file — try saving as Excel instead")
    elif ext in (".xlsx", ".xls"):
        return pd.read_excel(path)
    else:
        raise ValueError(f"Unsupported file type: {ext}")


# Every link column the checker looks at: (label, Columns attribute, report
# column). Missing columns are simply skipped.
LINK_FIELDS = [
    ("Image", "image", "Image 404"),
    ("Product", "url", "Product 404"),
    ("Document", "doc_urls", "Document 404"),
    ("Resource", "resource_urls", "Resource 404"),
    ("Update", "update_urls", "Update 404"),
]

# Cell values that mean "no link here".
EMPTY_MARKERS = {"", "-", "--", "n/a", "na", "none", "null"}

# One cell can hold several links. Split on a new line always, and on ";" or
# "," only when a new link follows — both can sit inside a real URL (image
# options like ";maxHeight=2000", or "&otilde;" in a file name).
_LINK_START = r"(?:[a-z][a-z0-9+.-]*://|www\.|//)"
_SPLIT = re.compile(r"\s*(?:[\r\n]+|[;,](?=\s*" + _LINK_START + r"))\s*", re.IGNORECASE)


def split_links(cell) -> list:
    """All the links in one cell, in order, without blanks or "--"."""
    text = clean(cell)
    if text.lower() in EMPTY_MARKERS:
        return []
    if text.startswith("data:"):  # an embedded image — its ";" isn't a separator
        return [text]
    return [p for p in _SPLIT.split(text) if p.strip().lower() not in EMPTY_MARKERS]


def link_fields(df) -> list:
    """[(label, column name, report column)] for the link columns this file has."""
    cols = Columns(df)
    return [(label, getattr(cols, attr), out) for label, attr, out in LINK_FIELDS
            if getattr(cols, attr)]


def cell_status(urls: list, results: dict) -> str:
    """One status for a cell. A single link keeps its plain label; a cell with
    several links names every link that isn't OK, so the bad one is easy to find."""
    if not urls:
        return "--"
    if len(urls) == 1:
        return results[urls[0]]
    bad = [(u, results[u]) for u in urls if "BROKEN" in results[u] or "REVIEW" in results[u]]
    if not bad:
        return f"OK (all {len(urls)} links)"
    good = len(urls) - len(bad)
    return f"{good} of {len(urls)} OK; " + "; ".join(f"{label}: {u}" for u, label in bad)


def _plan(df):
    """The links to check: per-row cells and the set of unique URLs."""
    fields = link_fields(df)
    cells = {}  # (row position, report column) -> [urls]
    for i in range(len(df)):
        for _label, col, out in fields:
            cells[(i, out)] = split_links(df[col].iloc[i])
    return fields, cells


def _check_unique(urls, session, executor, results: dict, on_done, stop=None) -> bool:
    """Checks each unique URL once (the same image or PDF is often shared by
    many rows), filling `results` {url: label} and calling on_done(url) as each
    finishes. Returns False if stopped; unchecked URLs get NOT_CHECKED."""
    futures = {executor.submit(check_url, session, u): u for u in urls}
    stopped = False
    try:
        for fut in as_completed(futures):
            if stop is not None and stop.is_set():
                stopped = True
                break
            u = futures[fut]
            try:
                results[u] = fut.result()[0]
            except Exception as e:  # safety net — never lose a whole run to one link
                results[u] = f"REVIEW - check failed ({str(e)[:40]})"
            on_done(u)
    finally:
        for f in futures:
            f.cancel()
    for u in urls:
        results.setdefault(u, NOT_CHECKED)
    return not stopped


def _problem_masks(df_out, report_cols):
    def has(word):
        mask = pd.Series(False, index=df_out.index)
        for c in report_cols:
            mask |= df_out[c].str.contains(word, na=False)
        return mask
    broken = has("BROKEN")
    return broken, has("REVIEW") & ~broken


def check_file(path: str, session: requests.Session, executor: ThreadPoolExecutor,
                progress_callback, log_callback, stop=None):
    """
    Checks every link column in a file (image, product page, documents,
    resources, updates) using the shared session/executor passed in. A cell
    may hold several links separated by ";" or ","; each is checked.

    Returns (broken_df, review_df, total_rows, total_broken, total_review).
    broken_df contains rows with at least one confirmed-dead link; review_df
    contains rows with an ambiguous response (needs login, still rate-limited
    after retry, server error, etc.) but nothing confirmed dead. Both carry a
    status column per link column ('Image 404', 'Document 404', ...).

    `stop` is an optional threading.Event: once set, links not yet checked
    are cancelled and labelled NOT_CHECKED (which lands them in review_df).
    """
    df = load_df(path)
    fields, cells = _plan(df)
    if not fields:
        raise ValueError("No link columns found (Image URL, Page URL, Document URLs, ...)\n"
                         f"Found: {', '.join(map(str, df.columns))}")

    total = len(df)
    name_col = Columns(df).name
    results = {}

    # Which rows wait on which URL, so a row is reported once all its links are in.
    row_urls = [set() for _ in range(total)]
    for (i, _out), urls in cells.items():
        row_urls[i].update(urls)
    url_rows = {}
    for i, urls in enumerate(row_urls):
        for u in urls:
            url_rows.setdefault(u, []).append(i)
    pending = [len(u) for u in row_urls]
    done = {"rows": sum(1 for n in pending if n == 0)}
    log_callback(f"{sum(len(u) for u in cells.values())} links, "
                 f"{len(url_rows)} unique to check", "dim")
    if total:
        progress_callback(int(done["rows"] / total * 100), done["rows"], total)

    def on_done(url):
        for i in url_rows[url]:
            pending[i] -= 1
            if pending[i]:
                continue
            done["rows"] += 1
            progress_callback(int(done["rows"] / total * 100), done["rows"], total)
            name = clean(df[name_col].iloc[i])[:40] if name_col else f"Row {i + 1}"
            for label, _col, out in fields:
                res = cell_status(cells[(i, out)], results)
                if "BROKEN" in res:
                    log_callback(f"[{i + 1}] {name} — {label}: {res}", "bad")
                elif "REVIEW" in res:
                    log_callback(f"[{i + 1}] {name} — {label}: {res}", "warn")

    if not _check_unique(list(url_rows), session, executor, results, on_done, stop):
        log_callback("Stopped — remaining links were not checked", "warn")

    df_out = df.copy()
    report_cols = [out for _l, _c, out in fields]
    for out in report_cols:
        df_out[out] = [cell_status(cells[(i, out)], results) for i in range(total)]

    broken_mask, review_mask = _problem_masks(df_out, report_cols)
    return (df_out[broken_mask].copy(), df_out[review_mask].copy(), total,
            int(broken_mask.sum()), int(review_mask.sum()))


# ── Pipeline entry point ────────────────────────────────────
# Same engine contract as the other QA tools (see product_name_qa/core.py),
# used by the Full QA Pipeline on its combined DataFrame.

NAME = "Link Check"

# Pipeline result key per report column.
_RESULT_KEYS = {"Image 404": "image_status", "Product 404": "product_status",
                "Document 404": "document_status", "Resource 404": "resource_status",
                "Update 404": "update_status"}
_NOTE_NAMES = {"Product": "Product URL"}


def missing_columns(df) -> list:
    if not link_fields(df):
        return ["Image URL, Page URL or Document URLs"]
    return []


def run(df, log, progress=None, stop=None) -> dict:
    rows = list(df[ROW_COL])
    fields, cells = _plan(df)
    urls = list(dict.fromkeys(u for us in cells.values() for u in us))
    results = {}
    count = {"done": 0}

    def on_done(_url):
        count["done"] += 1
        if progress and (count["done"] % 25 == 0 or count["done"] == len(urls)):
            progress(count["done"], len(urls))

    session, executor = new_session(), new_executor()
    try:
        if not _check_unique(urls, session, executor, results, on_done, stop):
            log("Stopped — remaining links were not checked", "warn")
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        session.close()

    out = {}
    for i, r in enumerate(rows):
        statuses = {key: "" for key in _RESULT_KEYS.values()}
        parts, any_link = [], False
        for label, _col, col_out in fields:
            res = cell_status(cells[(i, col_out)], results)
            statuses[_RESULT_KEYS[col_out]] = res
            any_link = any_link or bool(cells[(i, col_out)])
            if "BROKEN" in res or "REVIEW" in res:
                parts.append(f"{_NOTE_NAMES.get(label, label)}: {res}")
        labels = " ".join(statuses.values())
        if "BROKEN" in labels:
            status = "Broken"
        elif "REVIEW" in labels:
            status = "Review"
        elif not any_link:
            status = "Skip"
            parts = ["No links to check"]
        else:
            status = "Pass"
        out[r] = {**statuses, "qa_status": status, "qa_note": " | ".join(parts)}
    broken = sum(1 for v in out.values() if v["qa_status"] == "Broken")
    log(f"{broken} product(s) with broken links", "bad" if broken else "ok")
    return out
