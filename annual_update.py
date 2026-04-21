#!/usr/bin/env python3
"""
Annual Codeforces Short Problems Update
Run this once per year to get all the latest short problems.

This script:
1. Fetches new problems from Codeforces API
2. Scrapes only NEW problems that need statement lengths
3. Generates updated README with all short problems
4. Uses incremental approach - very fast after first run
"""
import argparse
from decimal import Decimal, InvalidOperation
import json
import os
import re
import requests
import sqlite3
import subprocess
import sys
import time
from pyquery import PyQuery as pq
from urllib.parse import unquote
from datetime import datetime

APRIL_FOOL_CONTESTS = (1505, 1331, 1145, 952, 784, 656, 409, 290, 171)
APRIL_FOOL_SQL = ",".join(map(str, APRIL_FOOL_CONTESTS))
BLOCK_MARKERS = (
    "just a moment",
    "your browser is being checked",
    "attention required",
    "cf-browser-verification",
)
REQUESTS_FETCHER = "requests"
CHROME_FETCHER = "chrome"
DEFAULT_BROWSER_TIMEOUT = 20
STATEMENT_STATUS_OK = "ok"
STATEMENT_STATUS_PDF = "pdf"
BROWSER_STATE_JS = f"""(() => {{
  const root = document.querySelector('.problem-statement');
  const contentType = (document.contentType || '').toLowerCase();
  const href = (window.location && window.location.href ? window.location.href : '').toLowerCase();
  const pdf = contentType.includes('pdf')
    || href.endsWith('.pdf')
    || href.includes('.pdf?')
    || !!document.querySelector(
      'pdf-viewer, '
      + 'embed[type="application/pdf"], embed[type="application/x-google-chrome-pdf"], '
      + 'object[type="application/pdf"], object[type="application/x-google-chrome-pdf"], '
      + 'iframe[type="application/pdf"], iframe[src$=".pdf"], iframe[src*=".pdf?"]'
    );
  const text = (document.documentElement ? document.documentElement.innerText : '').toLowerCase();
  const blocked = {json.dumps(list(BLOCK_MARKERS))}.some(marker => text.includes(marker));
  return JSON.stringify({{
    blocked,
    contentType,
    pdf,
    hasStatement: !!root
  }});
}})()"""
BROWSER_SOURCE_JS = """(() => {
  const xhr = new XMLHttpRequest();
  xhr.open('GET', window.location.href, false);
  xhr.withCredentials = true;
  xhr.send(null);
  const contentType = (xhr.getResponseHeader('Content-Type') || '').toLowerCase();
  return JSON.stringify({
    status: xhr.status,
    contentType,
    html: xhr.status === 200 && !contentType.includes('application/pdf') ? encodeURIComponent(xhr.responseText) : null
  });
})()"""


class ProblemScrapeError(RuntimeError):
    """Raised when a problem page cannot be parsed into a statement length."""


class PdfStatementError(ProblemScrapeError):
    """Raised when a problem statement is served as a PDF."""


def default_statement_fetcher():
    """Use Chrome by default on macOS, where the browser automation path exists."""
    return CHROME_FETCHER if sys.platform == "darwin" else REQUESTS_FETCHER


def parse_args():
    """Parse command-line options."""
    parser = argparse.ArgumentParser(description="Update the short Codeforces problem database.")
    parser.add_argument(
        "--statement-fetcher",
        choices=(REQUESTS_FETCHER, CHROME_FETCHER),
        default=os.getenv("CODEFORCES_STATEMENT_FETCHER", default_statement_fetcher()),
        help="How to fetch problem statements for length measurement.",
    )
    parser.add_argument(
        "--browser-timeout",
        type=int,
        dest="browser_timeout",
        default=int(os.getenv("CODEFORCES_BROWSER_TIMEOUT", DEFAULT_BROWSER_TIMEOUT)),
        help="Seconds to wait for a Chrome browser session to expose a problem statement.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=float(os.getenv("CODEFORCES_SCRAPE_DELAY", "0.5")),
        help="Delay between scraped problems.",
    )
    return parser.parse_args()

def ensure_schema(conn):
    """Create tables and apply lightweight schema migrations."""
    db = conn.cursor()

    db.execute('''CREATE TABLE IF NOT EXISTS problems (
        problem_id TEXT PRIMARY KEY,
        contest_id INTEGER,
        contest_index TEXT,
        problem_name TEXT,
        problem_type TEXT,
        problem_url TEXT,
        problem_statement_length INTEGER,
        difficulty_rating INTEGER,
        solved_by INTEGER,
        statement_fetch_status TEXT
    )''')

    db.execute('''CREATE TABLE IF NOT EXISTS tags (
        tag_id INTEGER PRIMARY KEY AUTOINCREMENT,
        tag_key TEXT UNIQUE
    )''')

    db.execute('''CREATE TABLE IF NOT EXISTS problems_tags (
        problem_id TEXT,
        tag_id INTEGER,
        FOREIGN KEY (problem_id) REFERENCES problems(problem_id),
        FOREIGN KEY (tag_id) REFERENCES tags(tag_id),
        PRIMARY KEY (problem_id, tag_id)
    )''')

    db.execute("PRAGMA table_info(problems)")
    problem_columns = {row[1] for row in db.fetchall()}
    if "statement_fetch_status" not in problem_columns:
        db.execute("ALTER TABLE problems ADD COLUMN statement_fetch_status TEXT")

    conn.commit()


def open_db():
    """Open the SQLite database with schema ensured."""
    conn = sqlite3.connect('codeforces.db')
    ensure_schema(conn)
    return conn


def configure_statement_session(session):
    """Apply the standard headers and optional cookies for statement requests."""
    session.headers.update({
        'User-Agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/124.0.0.0 Safari/537.36'),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Referer': 'https://codeforces.com/problemset',
    })

    cookie_header = os.getenv('CODEFORCES_COOKIES', '').strip()
    if cookie_header:
        session.headers['Cookie'] = cookie_header

    for env_name, cookie_name in (
        ('CODEFORCES_CF_CLEARANCE', 'cf_clearance'),
        ('CODEFORCES_JSESSIONID', 'JSESSIONID'),
    ):
        cookie_value = os.getenv(env_name, '').strip()
        if cookie_value:
            session.cookies.set(cookie_name, cookie_value, domain='codeforces.com')


def response_is_pdf(response):
    """Return True when an HTTP response is a PDF document."""
    content_type = (response.headers.get('Content-Type') or '').lower()
    return 'application/pdf' in content_type or response.content[:5] == b'%PDF-'


def probe_pdf_statement(problem_url):
    """Fallback probe used after scrape errors to classify PDF-backed statements."""
    session = requests.Session()
    configure_statement_session(session)
    try:
        response = session.get(problem_url, timeout=30)
        if response.status_code != 200:
            return False
        return response_is_pdf(response)
    except requests.RequestException:
        return False
    finally:
        session.close()


def mark_problem_as_pdf(db, problem_id):
    """Persist that a problem statement is handled as a PDF."""
    db.execute(
        "UPDATE problems SET problem_statement_length = NULL, statement_fetch_status = ? WHERE problem_id = ?",
        (STATEMENT_STATUS_PDF, problem_id),
    )


def get_current_status():
    """Check what we currently have"""
    conn = open_db()
    db = conn.cursor()

    db.execute("SELECT COUNT(*) FROM problems")
    total = db.fetchone()[0]
    
    db.execute(
        f"""SELECT COUNT(*) FROM problems
            WHERE problem_statement_length <= 1000
            AND difficulty_rating IS NOT NULL
            AND contest_id NOT IN ({APRIL_FOOL_SQL})"""
    )
    short = db.fetchone()[0]
    
    db.execute("SELECT MAX(contest_id) FROM problems")
    max_contest = db.fetchone()[0] or 0
    
    conn.close()
    return total, short, max_contest

def fetch_new_problems():
    """Fetch new problems from Codeforces API"""
    print("1. Fetching new problems from Codeforces API...")
    
    total, short, max_contest = get_current_status()
    print(f"   Current: {total:,} problems, {short} short, highest contest: {max_contest}")
    
    conn = open_db()
    db = conn.cursor()
    
    # Fetch from API
    url = "https://codeforces.com/api/problemset.problems"
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    data = response.json()
    
    problems = data['result']['problems']
    problemStatistics = data['result']['problemStatistics']
    
    print(f"   API has {len(problems)} total problems")
    
    # Create stats map
    stats_map = {}
    for stat in problemStatistics:
        if 'contestId' in stat and 'index' in stat:
            key = str(stat['contestId']) + stat['index']
            stats_map[key] = stat.get('solvedCount', 0)
    
    # Insert/update problems
    new_count = 0
    updated_count = 0
    
    for problem in problems:
        if 'contestId' not in problem:
            continue
        
        problem_id = str(problem['contestId']) + problem['index']
        rating = problem.get('rating', None)
        solved_by = stats_map.get(problem_id, 0)
        
        # Check if exists
        db.execute("SELECT problem_id, solved_by FROM problems WHERE problem_id = ?", (problem_id,))
        existing = db.fetchone()
        
        if not existing:
            # New problem
            new_count += 1
            db.execute(
                "INSERT INTO problems (problem_id, contest_id, contest_index, problem_name, problem_type, problem_url, difficulty_rating, solved_by) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (problem_id, 
                 int(problem['contestId']), 
                 problem['index'], 
                 problem['name'],
                 problem.get('type', 'PROGRAMMING'),
                 f"https://codeforces.com/problemset/problem/{problem['contestId']}/{problem['index']}",
                 rating,
                 solved_by))
        else:
            # Update solved count if changed
            if existing[1] != solved_by:
                db.execute("UPDATE problems SET solved_by = ? WHERE problem_id = ?", (solved_by, problem_id))
                updated_count += 1
        
        # Add tags for new problems
        if not existing and 'tags' in problem:
            for tag in problem['tags']:
                db.execute("INSERT OR IGNORE INTO tags (tag_key) VALUES (?)", (tag,))
                
                db.execute("SELECT tag_id FROM tags WHERE tag_key = ?", (tag,))
                tag_row = db.fetchone()
                if tag_row:
                    db.execute("INSERT OR IGNORE INTO problems_tags (problem_id, tag_id) VALUES (?,?)", 
                             (problem_id, tag_row[0]))
    
    conn.commit()
    conn.close()
    
    print(f"   Added {new_count} new problems, updated {updated_count} existing")
    return new_count


def extract_statement_length(statement_html):
    """Normalize a problem statement and measure the remaining HTML length."""
    if statement_html is None:
        raise ProblemScrapeError("problem statement content missing")

    wrapped_html = f'<div class="problem-statement">{statement_html}</div>'
    statement_root = pq(wrapped_html)
    statement_root.find('.header').remove()
    statement_root.find('.input-specification').remove()
    statement_root.find('.output-specification').remove()
    statement_root.find('.sample-tests').remove()

    # Browser automation sees the post-MathJax DOM, which adds large rendered
    # spans around formulas. Strip those generated nodes but keep the original
    # math/tex scripts so lengths stay comparable with raw source HTML.
    statement_root.find('.MathJax').remove()
    statement_root.find('.MathJax_Display').remove()
    statement_root.find('.MathJax_Preview').remove()
    for math_script in statement_root.find('script[type^="math/tex"]').items():
        math_script.removeAttr('id')

    statement = statement_root.html()

    if statement is None:
        raise ProblemScrapeError("problem statement content missing")

    return len(statement)


def extract_statement_length_from_page_html(page_html):
    """Extract the problem statement from a full page HTML document."""
    if page_html is None:
        raise ProblemScrapeError("page HTML missing")

    if page_html.lstrip().startswith("%PDF-"):
        raise PdfStatementError("statement is PDF")

    page_head = page_html[:5000].lower()
    if any(marker in page_head for marker in BLOCK_MARKERS):
        raise ProblemScrapeError("blocked by Cloudflare challenge")

    html_code = pq(page_html)
    statement_root = html_code.find('.problem-statement')
    pdf_root = html_code.find(
        'pdf-viewer, embed[type="application/pdf"], object[type="application/pdf"], '
        'iframe[type="application/pdf"], iframe[src$=".pdf"], iframe[src*=".pdf?"]'
    )

    if len(statement_root) == 0 and len(pdf_root) > 0:
        raise PdfStatementError("statement is PDF")

    if len(statement_root) == 0:
        raise ProblemScrapeError("problem statement container not found")

    return extract_statement_length(statement_root.html())


class RequestsStatementFetcher:
    """Fetch statements over plain HTTP requests."""

    label = "raw HTTP requests"

    def __init__(self):
        self.session = requests.Session()
        configure_statement_session(self.session)

    def get_length(self, problem_url):
        """Fetch and measure a Codeforces problem statement."""
        response = self.session.get(problem_url, timeout=30)
        if response.status_code != 200:
            raise ProblemScrapeError(f"HTTP {response.status_code}")
        if response_is_pdf(response):
            raise PdfStatementError("statement is PDF")
        return extract_statement_length_from_page_html(response.text)

    def close(self):
        """Release network resources."""
        self.session.close()


class AppleEventsStatementFetcher:
    """Fetch statements from a real macOS browser session via Apple Events."""

    label = None

    def __init__(self, timeout_seconds=DEFAULT_BROWSER_TIMEOUT):
        self.timeout_seconds = timeout_seconds
        self.window_id = None
        self.manual_prompted = False

    @staticmethod
    def _quote_applescript(value):
        """Escape a string for AppleScript."""
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    @staticmethod
    def _normalize_applescript_integer(value, description):
        """Parse AppleScript numeric output into a stable integer."""
        raw_value = (value or "").strip()
        if not raw_value:
            raise ProblemScrapeError(f"{description} returned empty output")

        normalized_value = raw_value
        upper_value = raw_value.upper()
        if re.fullmatch(r"\d+,\d+E[+-]?\d+", upper_value):
            normalized_value = raw_value.replace(",", ".")
        elif re.fullmatch(r"\d+(,\d{3})+", raw_value):
            normalized_value = raw_value.replace(",", "")

        try:
            numeric = Decimal(normalized_value)
        except InvalidOperation as e:
            raise ProblemScrapeError(f"{description} returned invalid integer output: {raw_value}") from e

        if numeric != numeric.to_integral_value():
            raise ProblemScrapeError(f"{description} returned non-integer output: {raw_value}")

        return int(numeric)

    def _run_applescript(self, *lines):
        """Run AppleScript and return stdout."""
        command = ["osascript"]
        for line in lines:
            command.extend(["-e", line])

        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            message = result.stderr.strip() or result.stdout.strip() or "unknown AppleScript error"
            raise ProblemScrapeError(f"{self.label} automation failed: {message}")
        return result.stdout.strip()

    def _ensure_window(self):
        """Create a dedicated browser window for scraping."""
        raise NotImplementedError

    def _open_url(self, url):
        """Navigate the automation tab to a new URL."""
        raise NotImplementedError

    def _execute_javascript(self, js):
        """Run JavaScript in the current automation tab."""
        raise NotImplementedError

    def _get_page_state(self):
        """Read the current browser page state via JavaScript."""
        raw_state = self._execute_javascript(BROWSER_STATE_JS)

        if not raw_state:
            return {}

        try:
            return json.loads(raw_state)
        except json.JSONDecodeError as e:
            raise ProblemScrapeError(f"{self.label} returned malformed page state: {e}") from e

    def _get_page_source(self):
        """Fetch the raw page source through the browser session."""
        raw_source = self._execute_javascript(BROWSER_SOURCE_JS)
        if not raw_source:
            raise ProblemScrapeError(f"{self.label} returned empty page source")

        try:
            payload = json.loads(raw_source)
        except json.JSONDecodeError as e:
            raise ProblemScrapeError(f"{self.label} returned malformed page source: {e}") from e

        status = payload.get("status")
        if status != 200:
            raise ProblemScrapeError(f"{self.label} source fetch returned HTTP {status}")

        content_type = (payload.get("contentType") or "").lower()
        if "application/pdf" in content_type:
            raise PdfStatementError("statement is PDF")

        html = payload.get("html")
        if html is None:
            raise ProblemScrapeError(f"{self.label} source fetch returned no HTML")

        return unquote(html)

    def _prompt_for_manual_step(self):
        """Let the user finish Cloudflare/login in the real browser."""
        if self.manual_prompted:
            return
        if not sys.stdin.isatty():
            raise ProblemScrapeError(f"{self.label} requires manual confirmation, but no interactive terminal is attached")

        print(f"   {self.label} is open. Complete any Cloudflare or login step there, then press Enter here to continue...")
        input()
        self.manual_prompted = True

    def get_length(self, problem_url):
        """Fetch and measure a Codeforces problem statement from a browser."""
        self._open_url(problem_url)
        deadline = time.time() + self.timeout_seconds

        while time.time() < deadline:
            state = self._get_page_state()
            if state.get("hasStatement"):
                return extract_statement_length_from_page_html(self._get_page_source())

            if state.get("pdf"):
                raise PdfStatementError("statement is PDF")

            if state.get("blocked"):
                self._prompt_for_manual_step()

            time.sleep(1)

        raise ProblemScrapeError(f"{self.label} did not expose the problem statement before timeout")

    def close(self):
        """The browser keeps its window/session open for reuse."""
        return None


class ChromeStatementFetcher(AppleEventsStatementFetcher):
    """Fetch statements from a real Google Chrome session on macOS."""

    label = "Google Chrome browser session"

    def _ensure_window(self):
        """Create a dedicated Chrome window for scraping."""
        if self.window_id is not None:
            return

        raw_window_id = self._run_applescript(
            'tell application "Google Chrome"',
            'activate',
            'make new window',
            'set URL of active tab of front window to "about:blank"',
            'return id of front window',
            'end tell',
        )
        self.window_id = self._normalize_applescript_integer(raw_window_id, f"{self.label} window id")

    def _open_url(self, url):
        """Navigate the automation tab to a new URL."""
        self._ensure_window()
        try:
            self._run_applescript(
                'tell application "Google Chrome"',
                'activate',
                f'set URL of active tab of window id {self.window_id} to {self._quote_applescript(url)}',
                'end tell',
            )
        except ProblemScrapeError:
            self.window_id = None
            self._ensure_window()
            self._run_applescript(
                'tell application "Google Chrome"',
                'activate',
                f'set URL of active tab of window id {self.window_id} to {self._quote_applescript(url)}',
                'end tell',
            )

    def _execute_javascript(self, js):
        """Run JavaScript in Chrome."""
        return self._run_applescript(
            'tell application "Google Chrome"',
            f'set stateJson to execute active tab of window id {self.window_id} javascript {self._quote_applescript(js)}',
            'return stateJson',
            'end tell',
        )


def create_statement_fetcher(args):
    """Build the requested statement fetcher."""
    if args.statement_fetcher == REQUESTS_FETCHER:
        return RequestsStatementFetcher()
    if args.statement_fetcher == CHROME_FETCHER:
        return ChromeStatementFetcher(timeout_seconds=args.browser_timeout)
    raise ValueError(f"Unsupported statement fetcher: {args.statement_fetcher}")


def scrape_missing_statements(args):
    """Scrape statement lengths for problems that don't have them"""
    fetcher = create_statement_fetcher(args)
    print(f"2. Scraping missing problem statement lengths using {fetcher.label}...")
    
    conn = open_db()
    db = conn.cursor()
    
    # Get problems without statement lengths
    db.execute("""
        SELECT problem_id, problem_url FROM problems 
        WHERE problem_statement_length IS NULL 
        AND COALESCE(statement_fetch_status, '') != ?
        AND difficulty_rating IS NOT NULL
        AND contest_id NOT IN ({})
        ORDER BY contest_id DESC
    """.format(APRIL_FOOL_SQL), (STATEMENT_STATUS_PDF,))
    
    problems = db.fetchall()
    total = len(problems)
    
    if total == 0:
        print("   All problems already have statement lengths or are already marked as handled PDFs!")
        conn.close()
        return {
            'scraped': 0,
            'short_found': 0,
            'failed': 0,
            'blocked': 0,
            'pdf_skipped': 0,
        }
    
    print(f"   Need to scrape {total} problems...")
    
    scraped = 0
    short_found = 0
    failed = 0
    blocked = 0
    pdf_skipped = 0
    sample_failures = []
    sample_pdfs = []
    
    try:
        for i, (problem_id, problem_url) in enumerate(problems):
            try:
                length = fetcher.get_length(problem_url)
                db.execute(
                    "UPDATE problems SET problem_statement_length = ?, statement_fetch_status = ? WHERE problem_id = ?",
                    (length, STATEMENT_STATUS_OK, problem_id),
                )
                conn.commit()
                scraped += 1

                if length <= 1000:
                    short_found += 1
                    if short_found % 10 == 0:
                        print(f"   Found {short_found} short problems so far...")

            except PdfStatementError as e:
                mark_problem_as_pdf(db, problem_id)
                conn.commit()
                pdf_skipped += 1
                if len(sample_pdfs) < 5:
                    sample_pdfs.append(f"{problem_id}: {e}")
            except requests.RequestException as e:
                failed += 1
                if len(sample_failures) < 5:
                    sample_failures.append(f"{problem_id}: network error ({e.__class__.__name__})")
            except ProblemScrapeError as e:
                if probe_pdf_statement(problem_url):
                    mark_problem_as_pdf(db, problem_id)
                    conn.commit()
                    pdf_skipped += 1
                    if len(sample_pdfs) < 5:
                        sample_pdfs.append(f"{problem_id}: statement is PDF (fallback probe after scrape error: {e})")
                    continue
                failed += 1
                if "Cloudflare" in str(e):
                    blocked += 1
                if len(sample_failures) < 5:
                    sample_failures.append(f"{problem_id}: {e}")
            except Exception as e:
                failed += 1
                if len(sample_failures) < 5:
                    sample_failures.append(f"{problem_id}: unexpected error ({e.__class__.__name__})")
            
            # Progress every 100
            if (i + 1) % 100 == 0:
                progress = (i + 1) / total * 100
                print(
                    f"   Progress: {i+1}/{total} ({progress:.1f}%) - "
                    f"{short_found} short found, {scraped} scraped, {pdf_skipped} pdf skipped, {failed} failed"
                )
            
            time.sleep(args.delay_seconds)
    finally:
        fetcher.close()
        conn.close()

    print(f"   Scraped {scraped} problems, found {short_found} new short problems")

    if pdf_skipped:
        print(f"   Marked {pdf_skipped} PDF statements as handled")
        for pdf_problem in sample_pdfs:
            print(f"   Sample PDF: {pdf_problem}")

    if failed:
        print(f"   Failed to scrape {failed} problems ({blocked} blocked by Cloudflare)")
        for failure in sample_failures:
            print(f"   Sample failure: {failure}")

    if args.statement_fetcher == REQUESTS_FETCHER and blocked and scraped == 0 and pdf_skipped == 0:
        print("   No statement lengths were updated. Codeforces returned challenge pages instead of problem statements.")
        print("   Retry with --statement-fetcher chrome from a logged-in Chrome session.")
    elif args.statement_fetcher == CHROME_FETCHER and scraped == 0 and pdf_skipped == 0:
        print("   Chrome mode fetched no statements.")
        print("   Make sure Chrome can open a problem page normally and allow this terminal to control Google Chrome when macOS prompts you.")

    return {
        'scraped': scraped,
        'short_found': short_found,
        'failed': failed,
        'blocked': blocked,
        'pdf_skipped': pdf_skipped,
    }

def generate_readme():
    """Generate complete README with all short problems"""
    print("3. Generating updated README...")
    
    conn = open_db()
    conn.row_factory = sqlite3.Row
    db = conn.cursor()
    
    # Generate problem tables
    f = open('problem_table.txt', 'w', encoding='utf-8')
    problem_stats_f = open('problem_stats_table.txt', 'w', encoding='utf-8')
    stats = {}
    
    for x in range(800, 4000, 100):
        db.execute(f"""SELECT problem_id, problem_name, problem_url, problem_statement_length, 
                   difficulty_rating, solved_by FROM problems 
                   WHERE difficulty_rating = {x}
                   AND problem_statement_length <= 1000 
                   AND problem_statement_length IS NOT NULL
                   AND contest_id not in ({APRIL_FOOL_SQL})
                   ORDER BY contest_id, contest_index""")
        problems = db.fetchall()
        
        if len(problems) >= 1:
            f.write("<details open>\n"
                    "  <summary><span id=" + str(x) + ">Rating " + str(x) + "</span></summary>\n\n"
                    )
            f.write("|# | ID | Problem  | Rating |\n"
                    "|--- | ---| ----- | ---------- |\n")
            index = 1
            for row in problems:
                try:
                    f.write(
                        "|" + str(index) + "|" + row['problem_id'] + "|<a href=\"" + row['problem_url'] + "\" target=\"_blank\">" + row['problem_name'] + "</a>|"
                        + str(row['difficulty_rating']) + "|\n")
                except Exception:
                    continue
                index = index + 1
            f.write("</details>")
            f.write("\n\n")
            stats[str(x)] = str(index - 1)
    
    # Generate stats table
    if stats:
        problem_stats_f.write("| Skill Level | Problems |\n"
                              "|:---:|:---:|\n")
        
        skill_levels = [
            ("Newbie", ["800", "900", "1000", "1100"]),
            ("Pupil", ["1200", "1300"]),
            ("Specialist", ["1400", "1500"]),
            ("Expert", ["1600", "1700", "1800"]),
            ("Candidate Master", ["1900", "2000"]),
            ("Master", ["2100", "2200"]),
            ("International Master", ["2300"]),
            ("Grandmaster", ["2400", "2500"]),
            ("International GM", ["2600", "2700", "2800", "2900"]),
            ("Legendary GM", ["3000", "3100", "3200", "3300", "3400", "3500"])
        ]
        
        for title, ratings in skill_levels:
            links = []
            for rating in ratings:
                if rating in stats:
                    links.append(f"[{rating}](#{rating}) ({stats[rating]})")
            if links:
                problem_stats_f.write(f"| {title} | {' • '.join(links)} |\n")
    
    f.close()
    problem_stats_f.close()
    
    # Update README
    total_count = sum(int(v) for v in stats.values())
    today = datetime.now().strftime('%Y-%m-%d')
    
    with open('problem_stats_table.txt', 'r', encoding='utf-8') as f:
        stats_content = f.read().strip()
    
    with open('problem_table.txt', 'r', encoding='utf-8') as f:
        problem_content = f.read().strip()
    
    header = f"""# Short Codeforces Problems

**{total_count}+ problems with statements under 1000 characters**

*Updated: {today}*

## Problem Lists

"""
    
    readme_content = header + stats_content + "\n\n## Updating the List\n\nCodeforces blocks raw HTTP scraping with Cloudflare (confirmed 2026). Use Chrome:\n\n```bash\npython annual_update.py --statement-fetcher chrome\n```\n\nChrome setup:\n1. Open Chrome and log into Codeforces\n2. When asked, allow terminal to control Google Chrome\n\n" + problem_content
    
    with open('README.md', 'w', encoding='utf-8') as f:
        f.write(readme_content)
    
    conn.close()
    
    print(f"   Generated README with {total_count} short problems")
    return total_count

def main():
    args = parse_args()
    print("=== ANNUAL CODEFORCES SHORT PROBLEMS UPDATE ===")
    print(f"Start time: {datetime.now()}")
    
    # Step 1: Fetch new problems
    new_problems = fetch_new_problems()
    
    # Step 2: Scrape missing statements
    scrape_stats = scrape_missing_statements(args)
    
    # Step 3: Generate README
    if scrape_stats['failed'] and scrape_stats['scraped'] == 0:
        print("3. Skipping README generation because statement scraping did not succeed.")
        total_short = get_current_status()[1]
    else:
        total_short = generate_readme()
    
    # Final stats
    conn = open_db()
    db = conn.cursor()
    db.execute("SELECT MAX(contest_id) FROM problems")
    max_contest = db.fetchone()[0]
    conn.close()
    
    print(f"\n=== UPDATE COMPLETE ===")
    print(f"New problems added: {new_problems}")
    print(f"New short problems found: {scrape_stats['short_found']}")
    if scrape_stats['pdf_skipped']:
        print(f"PDF statements marked handled: {scrape_stats['pdf_skipped']}")
    if scrape_stats['failed']:
        print(f"Statement scrape failures: {scrape_stats['failed']} ({scrape_stats['blocked']} blocked by Cloudflare)")
    print(f"Total short problems: {total_short}")
    print(f"Up to contest: {max_contest}")
    print(f"End time: {datetime.now()}")
    
    # Clean up temp files
    for temp_file in ['problem_table.txt', 'problem_stats_table.txt']:
        try:
            os.remove(temp_file)
        except:
            pass

if __name__ == "__main__":
    main()
