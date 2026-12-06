"""
JobFill local server - feeds the Chrome extension (extension/) with Rohit's profile, the answer bank,
and the tailored resume / cover letter for whichever job the open application page belongs to.

  python src/autofill_server.py            # serves on http://127.0.0.1:8765 (localhost only)

Endpoints (only reachable from the extension: requests carrying a web-page Origin are refused):
  GET  /health                 -> {"ok": true}
  POST /context {"urls": [...]} -> profile, rules, matched job, resume + cover letter (base64)
  POST /report  {"job_id", "url", "report"} -> writes applications/<id>/form_report.json
                                  (or data/form_reports/<host>.json when no job matched)
  POST /applied {"job_id"} -> confirmation seen after Rohit's Submit: status applied + data/applied_log.csv
  POST /learn   {"job_id", "url", "items": [{label, kind, value}]} -> answers Rohit typed/picked himself.
                Short / choice answers -> data/learned.json (reused on every form, exact question match).
                Long free text or questions naming the company -> applications/<id>/answers.json only.
"""
import base64, csv, json, re, subprocess, sys, threading, time, uuid as _uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# ANSI colours for hunt log terminal output
_ANSI = {'INFO': '\033[0m', 'OK': '\033[32m', 'SKIP': '\033[33m',
         'ERR': '\033[31m', 'Q': '\033[36m', 'WAIT': '\033[90m'}
_RESET = '\033[0m'

ROOT = Path(__file__).resolve().parent.parent
PORT = 8765

# Resolve claude CLI once at startup — try PATH first, then known install locations
def _find_claude() -> str:
    import shutil
    full = shutil.which("claude")
    if full:
        return full  # full path e.g. C:\Users\rohit\.local\bin\claude.exe
    for p in [
        Path.home() / ".local" / "bin" / "claude.exe",
        Path.home() / ".local" / "bin" / "claude",
    ]:
        if p.exists():
            return str(p)
    return "claude"  # will fail at call time with a clear FileNotFoundError

CLAUDE_CMD = _find_claude()
print(f"[server] claude CLI: {CLAUDE_CMD}", flush=True)


def active_profile_dir() -> Path:
    """Return the directory for the currently active profile (profiles/<name>/ or data/ as fallback)."""
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        name = cfg.get("active_profile", "")
        if name:
            d = ROOT / "profiles" / name
            if d.exists():
                return d
    except Exception:
        pass
    return ROOT / "data"


def list_profiles():
    """Return (profiles_list, active_name)."""
    p = ROOT / "profiles"
    profiles = sorted(d.name for d in p.iterdir() if d.is_dir()) if p.exists() else []
    try:
        active = json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("active_profile", "")
    except Exception:
        active = ""
    return profiles, active


def switch_profile(name: str) -> bool:
    """Update config.json active_profile. Returns True on success."""
    if not name or not (ROOT / "profiles" / name).exists():
        return False
    cfg_path = ROOT / "config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["active_profile"] = name
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

COUNTRY_SALARY_KEY = {"United Kingdom": "UK/London", "UK": "UK/London"}
CITY_COUNTRY = [
    (r"berlin|munich|münchen|hamburg|frankfurt|cologne|köln|stuttgart|germany|deutschland", "Germany"),
    (r"amsterdam|rotterdam|utrecht|eindhoven|the hague|netherlands", "Netherlands"),
    (r"dublin|cork|ireland", "Ireland"),
    (r"london|manchester|edinburgh|cambridge|united kingdom|\buk\b", "UK"),
    (r"warsaw|warszawa|krakow|kraków|wroclaw|wrocław|gdansk|poland", "Poland"),
    (r"tokyo|osaka|fukuoka|japan", "Japan"),
    (r"helsinki|espoo|finland", "Finland"),
    (r"singapore", "Singapore"),
    (r"pune|mumbai|bangalore|bengaluru|hyderabad|chennai|delhi|noida|gurgaon|gurugram|kolkata|ahmedabad|india|naukri", "India"),
]


def load_jobs():
    p = ROOT / "data" / "jobs.csv"
    if not p.exists():
        return []
    with open(p, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def match_job(urls):
    """Find the job whose ATS id appears in one of the page URLs (top tab URL or iframe URL)."""
    urls = [u for u in urls if u]
    best = None
    for job in load_jobs():
        parts = job["job_id"].split("-", 2)
        if len(parts) < 3:
            continue
        tail = parts[2]
        if len(tail) < 6:
            continue
        rx = re.compile(r"(?<![\w-])" + re.escape(tail) + r"(?![\w])", re.I)
        if any(rx.search(u) for u in urls):
            has_app = (ROOT / "applications" / job["job_id"]).exists()
            if best is None or (has_app and not best[1]):
                best = (job, has_app)
    if best:
        return best[0]
    # fall back to application folders (jobs.csv may have been refreshed without the job)
    for jf in (ROOT / "applications").glob("*/job.json"):
        job = json.loads(jf.read_text(encoding="utf-8"))
        if any(job.get("url") and job["url"].split("?")[0].rstrip("/") in u for u in urls):
            return job
    return None


def b64(path: Path):
    return base64.b64encode(path.read_bytes()).decode()


def build_context(urls, page_text=""):
    pdir = active_profile_dir()
    profile = json.loads((pdir / "profile.json").read_text(encoding="utf-8"))
    rules = overridden_rules(json.loads((pdir / "answers.json").read_text(encoding="utf-8"))["rules"])
    job = match_job(urls)
    ctx = {"profile": profile, "rules": rules, "job": job, "app_rules": [], "resume": None, "cover": None,
           "learned_rules": learned_rules()}

    country = (job or {}).get("country") or ""
    if not country:
        hay = " ".join(urls) + " " + page_text[:4000]
        for rx, c in CITY_COUNTRY:
            if re.search(rx, hay, re.I):
                country = c
                break
    ctx["country"] = country
    sal = profile.get("salary_expectations_by_location", {})
    ask = sal.get(COUNTRY_SALARY_KEY.get(country, country), "")
    ctx["salary_ask"] = ask
    ctx["why_country"] = profile.get("why_country_scripts", {}).get(country, "")

    # Rohit (2026-11-02): "i really dont want to submit them on own". Jobs the autopilot verified (to_submit) are
    # submitted by JobFill itself in his Chrome. If a CAPTCHA / emailed code appears, the tab stays open for him.
    ctx["autosubmit"] = False
    if job:
        try:
            st = json.loads((ROOT / "data" / "autopilot_state.json").read_text(encoding="utf-8")).get(job["job_id"], {})
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("autopilot", {})
            ctx["autosubmit"] = bool(st.get("to_submit")) and cfg.get("chrome_submit", True) and job.get("status") == "ready"
        except Exception:
            pass

    fname_prefix = profile.get("legal_name", "").replace(" ", "_") or "Resume"
    app_dir = ROOT / "applications" / job["job_id"] if job else None
    if app_dir and app_dir.exists():
        pdfs = [p for p in app_dir.glob(f"{fname_prefix}_*.pdf") if "cover" not in p.name.lower()]
        if not pdfs:  # fallback: any non-cover PDF
            pdfs = [p for p in app_dir.glob("*.pdf") if "cover" not in p.name.lower()]
        if pdfs:
            ctx["resume"] = {"name": pdfs[0].name, "type": "application/pdf", "b64": b64(pdfs[0])}
        cl = app_dir / f"{fname_prefix}_Cover_Letter.txt"
        if not cl.exists():
            cl = app_dir / "cover_letter.txt"
        if cl.exists():
            ctx["cover"] = {"name": cl.name, "type": "text/plain", "b64": b64(cl),
                            "text": cl.read_text(encoding="utf-8")}
        ans = app_dir / "answers.json"
        if ans.exists():
            data = json.loads(ans.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "rules" not in data:   # simple {"question text": "answer"} map
                data = [{"q": re.escape(k.lower().strip()[:80]), "a": v} for k, v in data.items()]
            elif isinstance(data, dict):
                data = data["rules"]
            ctx["app_rules"] = data
    if ctx["resume"] is None:
        for m in [pdir / "master.pdf", ROOT / "resume" / "master.pdf"]:
            if m.exists():
                rname = fname_prefix + "_Resume.pdf" if fname_prefix != "Resume" else "Resume.pdf"
                ctx["resume"] = {"name": rname, "type": "application/pdf", "b64": b64(m)}
                break
    return ctx


def save_report(body):
    job_id = body.get("job_id")
    report = body.get("report") or {}
    report["url"] = body.get("url")
    report["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if job_id and (ROOT / "applications" / job_id).exists():
        out = ROOT / "applications" / job_id / "form_report.json"
    else:
        host = re.sub(r"[^\w.-]", "_", urlparse(body.get("url") or "").netloc or "unknown")
        out = ROOT / "data" / "form_reports" / f"{host}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
    # merge per frame: Greenhouse embeds etc. report from several frames
    old = {}
    if out.exists():
        try:
            old = json.loads(out.read_text(encoding="utf-8"))
        except Exception:
            old = {}
    frames = old.get("frames", {}) if old.get("url_top") == body.get("url_top") else {}
    frames[body.get("frame_url") or "top"] = report
    merged = {"job_id": job_id, "url_top": body.get("url_top"), "saved_at": report["saved_at"], "frames": frames}
    needs = [f for fr in frames.values() for f in fr.get("needs", [])]
    consent = [f for fr in frames.values() for f in fr.get("consent", [])]
    merged["summary"] = {"filled": sum(len(fr.get("filled", [])) for fr in frames.values()),
                         "needs_input": len(needs), "consent_for_rohit": len(consent)}
    out.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(out.relative_to(ROOT))


def _learned_path() -> Path:
    d = active_profile_dir()
    return d / "learned.json"

JOB_ID_RX = re.compile(r"^[\w.-]{3,120}$")
LONG_ANSWER = 150          # longer free text is usually specific to one company / role


def norm_q(s):
    return re.sub(r"\s+", " ", str(s or "").replace("*", "")).strip().lower()


def load_learned():
    try:
        return json.loads(_learned_path().read_text(encoding="utf-8"))
    except Exception:
        return {"_note": "Answers typed or picked on application forms (learned by JobFill). "
                         "Edit or delete entries freely.", "answers": {}}


def synonyms(v):
    """Extra option patterns so an answer picked on one form matches the wording on other forms."""
    l = v.lower()
    out = []
    if re.fullmatch(r"(cis ?(gender)? ?)?(male|man)", l):
        out.append(r"^(cis ?(gender)? ?)?(male|man)\b")
    elif re.fullmatch(r"(cis ?(gender)? ?)?(female|woman)", l):
        out.append(r"^(cis ?(gender)? ?)?(female|woman)\b")
    if re.search(r"(?<!american )\bindian\b", l):
        out += [r"^(?!.*american indian).*\bindian\b", r"south asian", r"^asian\b(?!.*(chinese|pakistani|bangladeshi|any other|other asian))"]
    elif re.search(r"south asian", l):
        out += [r"south asian", r"^asian\b"]
    if re.search(r"heterosexual|straight", l):
        out.append(r"heterosexual|straight")
    if re.fullmatch(r"(yes|no)\b.*", l):
        out.append("^" + l.split()[0] + r"\b")
    if re.search(r"not a (protected )?veteran|i am not a", l):
        out.append(r"not a (protected )?veteran|^i am not\b")
    return out


def overridden_rules(rules):
    """Rohit's corrections to a generic rule (e.g. eeo_gender) replace that rule's answer on every form."""
    ov = load_learned().get("overrides", {})
    out = []
    for r in rules:
        o = ov.get(r.get("id"))
        if o and o.get("values"):
            r = dict(r)
            vals = o["values"]
            r["a"] = vals[0]
            exact = "|".join("^" + re.escape(x.strip().lower()) + "$" for x in vals)
            r["pick"] = "||".join([exact] + [p for x in vals for p in synonyms(x)])
            r.pop("choice_only", None)
            r.pop("avoid", None)
            r["_learned"] = True
        out.append(r)
    return out


def learned_rules():
    out = []
    for k, e in load_learned().get("answers", {}).items():
        if not e.get("a"):
            continue
        r = {"id": "learned", "q": "^" + re.escape(k[:120]), "a": e["a"]}
        if " | " in e["a"]:                     # multi-select: accept any of the picked options
            r["pick"] = "|".join("^" + re.escape(x.strip().lower()) + "$" for x in e["a"].split(" | "))
        out.append(r)
    return out


def save_learned(body):
    job_id = body.get("job_id") or ""
    app_dir = ROOT / "applications" / job_id if JOB_ID_RX.match(job_id) else None
    if app_dir and not app_dir.is_dir():
        app_dir = None
    company = ""
    if app_dir and (app_dir / "job.json").exists():
        try:
            company = json.loads((app_dir / "job.json").read_text(encoding="utf-8")).get("company", "")
        except Exception:
            pass
    company_l = company.lower().strip()
    host = urlparse(body.get("url") or "").netloc
    data = load_learned()
    ans = data.setdefault("answers", {})
    ovs = data.setdefault("overrides", {})
    base_rules = {r.get("id"): r for r in json.loads((active_profile_dir() / "answers.json").read_text(encoding="utf-8"))["rules"]}
    job_answers, saved = {}, {"global": 0, "job": 0, "rule": 0}
    for it in (body.get("items") or [])[:60]:
        label = re.sub(r"\s+", " ", str(it.get("label", ""))).strip()[:300]
        value = str(it.get("value", "")).strip()[:4000]
        if len(label) < 3 or not value:
            continue
        rule = base_rules.get(it.get("rule"))
        templated = bool(rule and "{" in (str(rule.get("a", "")) + str(rule.get("pick", ""))))  # job_city, salary...
        # a correction of a generic rule's answer (gender, ethnicity, relocation...) becomes the new answer everywhere
        if rule and not templated and not rule.get("never") and not rule.get("ack") and len(value) <= LONG_ANSWER:
            o = ovs.setdefault(rule["id"], {"values": []})
            o["values"] = [value] + [x for x in o["values"] if x.lower() != value.lower()][:9]
            o["last"] = time.strftime("%Y-%m-%d")
            o.setdefault("replaced", it.get("old"))
            saved["rule"] += 1
        job_specific = templated or (it.get("kind") == "text" and len(value) > LONG_ANSWER) or (
            len(company_l) > 2 and company_l in label.lower())
        if job_specific:
            if app_dir:
                job_answers[label] = value
                saved["job"] += 1
            continue
        k = norm_q(label)
        old = ans.get(k, {})
        ans[k] = {"q": label, "a": value, "kind": it.get("kind"), "seen": old.get("seen", 0) + 1,
                  "first": old.get("first") or time.strftime("%Y-%m-%d"), "last": time.strftime("%Y-%m-%d"),
                  "from": host, "job_id": job_id or None}
        saved["global"] += 1
    if saved["global"] or saved["rule"]:
        _learned_path().write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    if job_answers:
        f = app_dir / "answers.json"
        cur = {}
        if f.exists():
            try:
                cur = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                cur = {}
        if isinstance(cur, dict) and "rules" not in cur:
            cur.update(job_answers)
            f.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    return saved


def mark_applied(body):
    """The extension saw an ATS confirmation after Rohit clicked Submit: mark the job applied + log it."""
    import csv, subprocess, sys
    from datetime import date
    job_id = str(body.get("job_id") or "")
    if not JOB_ID_RX.match(job_id):
        return False
    rows = list(csv.DictReader(open(ROOT / "data" / "jobs.csv", encoding="utf-8")))
    row = next((r for r in rows if r["job_id"] == job_id), None)
    if not row or row["status"] in ("applied", "interview", "offer", "rejected"):
        return False
    how = "jobfill-auto" if body.get("how") == "jobfill-auto" else "submit-queue"
    who = "submitted by JobFill (auto)" if how == "jobfill-auto" else "submitted by Rohit"
    subprocess.run([sys.executable, str(ROOT / "src" / "app.py"), "status", job_id, "applied",
                    f"{who} {date.today()} (confirmation seen by JobFill)"], cwd=ROOT, check=True)
    led = ROOT / "data" / "applied_log.csv"
    new = not led.exists()
    with open(led, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "job_id", "company", "how"])
        w.writerow([str(date.today()), job_id, row["company"], how])
    st = ROOT / "data" / "autopilot_state.json"
    if st.exists():
        s = json.loads(st.read_text(encoding="utf-8"))
        if job_id in s:
            s[job_id]["to_submit"] = False; s[job_id]["result"] = "applied"
            st.write_text(json.dumps(s, indent=1), encoding="utf-8")
    return True


CHATBOT_NEEDS   = ROOT / "data" / "chatbot_needs.json"
CHATBOT_ANSWERS = ROOT / "data" / "chatbot_answers.json"


def _claude_answer_question(qid: str, question: str, options: list, job_id: str):
    """Background thread: calls `claude -p` to answer a chatbot question, writes to chatbot_answers.json."""
    try:
        pdir = active_profile_dir()
        profile = json.loads((pdir / "profile.json").read_text(encoding="utf-8"))
    except Exception:
        profile = {}
    name        = profile.get("legal_name", "the applicant")
    title       = profile.get("current_title", "")
    employer    = profile.get("current_employer", "")
    yr          = profile.get("years_experience", "")
    city        = profile.get("city", "")
    nationality = profile.get("nationality", "Indian")
    passport    = profile.get("passport", {}).get("valid", False)
    linkedin    = profile.get("linkedin", "")
    edu         = profile.get("education", {})
    degree      = edu.get("degree", "")
    school      = edu.get("school_short") or edu.get("school", "")
    grad_yr     = edu.get("end_year", "")
    grad_mo     = edu.get("end_month", "")
    start_yr    = edu.get("start_year", "")
    notice      = profile.get("notice_period_days", "")
    ctc         = profile.get("current_ctc_lpa", "")
    exp_ctc     = profile.get("expected_ctc_lpa", "")
    gender      = profile.get("gender", "")
    dob         = profile.get("date_of_birth", "")
    pan         = profile.get("pan", "")

    # Derive current age from DOB
    age_str = ""
    if dob:
        try:
            from datetime import date as _date
            bd = _date.fromisoformat(dob)
            today = _date.today()
            age = today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))
            age_str = f"{age} years old"
        except Exception:
            pass

    profile_block = (
        f"Name: {name}\n"
        f"Gender: {gender}\n"
        f"Date of birth: {dob} ({age_str})\n"
        f"Nationality: {nationality} (Indian citizen)\n"
        f"Has valid passport: {'Yes' if passport else 'No'}\n"
        f"Work authorization: Currently authorised to work in India only. "
        f"For any job OUTSIDE India, requires employer visa sponsorship. "
        f"Has Indian passport so can apply for work visas abroad.\n"
        f"Location: {city}, Maharashtra, India\n"
        f"LinkedIn: {linkedin}\n\n"
        f"Education:\n"
        f"  Degree: {degree}\n"
        f"  Institution: {school}\n"
        f"  Duration: {start_yr} – {grad_mo} {grad_yr} (COMPLETED)\n"
        f"  Field: Computer Science / Data & Analytics\n\n"
        f"Work experience ({yr} years total):\n"
        f"  Current: {title} at {employer} (Pune)\n"
        f"  Specialisation: Varicent ICM/SPM (incentive compensation management), "
        f"data modelling, Excel/Advanced Excel, formula writing, report building\n"
        f"  Also familiar with: SQL, Python basics, data pipelines\n\n"
        f"Job preferences:\n"
        f"  Notice period: {notice} days (3 months)\n"
        f"  Current CTC: {ctc} LPA\n"
        f"  Expected CTC: {exp_ctc} LPA\n"
        f"  PAN: {pan}\n"
        f"  Open to: hybrid or on-site, relocate within India\n\n"
        f"Key assumptions to use when answering:\n"
        f"  - For work authorisation / visa questions for India jobs: 'Authorised to work'\n"
        f"  - For work authorisation outside India: 'Will require visa sponsorship'\n"
        f"  - For 'are you legally eligible to work': Yes (for India), 'will need sponsorship' (outside India)\n"
        f"  - For gender: Female\n"
        f"  - For fresher/experienced: Experienced\n"
        f"  - For highest qualification: Master's degree (MCA)\n"
        f"  - For current salary: 4.8 LPA\n"
        f"  - For expected salary: 10 LPA\n"
        f"  - For notice period: 90 days / 3 months\n"
        f"  - For relocation: Yes, open to relocation within India\n"
        f"  - For immediate joiner: No, 90 days notice\n"
        f"  - For professional certifications: None beyond MCA degree\n"
        f"  - For years of relevant experience: ~3 years\n"
    )

    opts_str = ""
    if options:
        opts_str = f"\nOptions (pick one EXACTLY as written, no rephrasing): {' | '.join(options[:10])}"

    prompt = (
        f"You are a job-application form-filling assistant. Do NOT use any tools or read any files.\n"
        f"All information you need is provided in the applicant profile below.\n"
        f"Output ONLY the answer — no explanation, no preamble, no reasoning.\n\n"
        f"=== APPLICANT PROFILE ===\n{profile_block}\n"
        f"{opts_str}\n\n"
        f"Question: {question}\n\n"
        f"Rules:\n"
        f"- Options given → reply with ONLY the exact option text that best fits.\n"
        f"- Free text → reply with 1-2 sentences max, truthful, using the profile above.\n"
        f"- Use the 'Key assumptions' section to answer standard form questions confidently.\n"
        f"- Never say you cannot answer or that information is unavailable."
    )
    print(f"\033[36m[claude] → [{qid[:8]}] profile={name} | Q: {question[:70]}\033[0m", flush=True)
    if options:
        print(f"\033[36m[claude]   opts: {' | '.join(options[:6])}\033[0m", flush=True)
    t0 = time.time()
    try:
        result = subprocess.run(
            [CLAUDE_CMD, "-p", prompt, "--model", "claude-haiku-5-5", "--allowedTools", ""],
            capture_output=True, text=True, timeout=45, encoding="utf-8",
        )
        elapsed = round(time.time() - t0, 1)
        answer = (result.stdout or "").strip()
        if not answer:
            err = (result.stderr or "").strip()[:120]
            print(f"\033[31m[claude] ✗ [{qid[:8]}] empty reply in {elapsed}s — stderr: {err}\033[0m", flush=True)
            return
        data = {}
        if CHATBOT_ANSWERS.exists():
            try: data = json.loads(CHATBOT_ANSWERS.read_text(encoding="utf-8"))
            except Exception: data = {}
        data[qid] = answer
        CHATBOT_ANSWERS.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"\033[32m[claude] ✓ [{qid[:8]}] {elapsed}s → \"{answer[:70]}\"\033[0m", flush=True)
    except subprocess.TimeoutExpired:
        print(f"\033[31m[claude] ✗ [{qid[:8]}] TIMEOUT after 45s — claude took too long\033[0m", flush=True)
    except FileNotFoundError:
        print(f"\033[31m[claude] ✗ claude not found at: {CLAUDE_CMD}\033[0m", flush=True)
        print(f"\033[31m[claude]   Make sure Claude CLI is installed and in PATH\033[0m", flush=True)
    except Exception as e:
        print(f"\033[31m[claude] ✗ [{qid[:8]}] error: {e}\033[0m", flush=True)


def save_chatbot_question(body):
    qid = _uuid.uuid4().hex
    q = {
        "id": qid,
        "question": str(body.get("question", ""))[:500],
        "options": [str(o)[:100] for o in (body.get("options") or [])[:20]],
        "type": str(body.get("type", "text")),
        "job_id": str(body.get("job_id", "")),
        "ts": int(time.time()),
    }
    items = []
    if CHATBOT_NEEDS.exists():
        try: items = json.loads(CHATBOT_NEEDS.read_text(encoding="utf-8"))
        except Exception: items = []
    items.append(q)
    CHATBOT_NEEDS.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
    kind = "chips" if q["options"] else "text"
    print(f"\033[90m[chatbot] received [{qid[:8]}] type={kind} | {q['question'][:70]}\033[0m", flush=True)
    # Answer asynchronously via Claude CLI
    t = threading.Thread(target=_claude_answer_question,
                         args=(qid, q["question"], q["options"], q["job_id"]),
                         daemon=True)
    t.start()
    return qid


def get_chatbot_answer(qid):
    if not CHATBOT_ANSWERS.exists():
        return None
    try: data = json.loads(CHATBOT_ANSWERS.read_text(encoding="utf-8"))
    except Exception: return None
    answer = data.get(qid)
    if answer is None:
        return None
    del data[qid]
    CHATBOT_ANSWERS.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    if CHATBOT_NEEDS.exists():
        try:
            items = json.loads(CHATBOT_NEEDS.read_text(encoding="utf-8"))
            CHATBOT_NEEDS.write_text(json.dumps([i for i in items if i.get("id") != qid], indent=1, ensure_ascii=False), encoding="utf-8")
        except Exception: pass
    print(f"\033[32m[chatbot] delivered [{qid[:8]}] → \"{str(answer)[:60]}\"\033[0m", flush=True)
    return answer


def hunt_log(body):
    level = body.get('level', 'INFO')
    msg   = body.get('msg', '')
    idx   = body.get('job_idx')
    total = body.get('job_total')
    title = body.get('job_title', '')
    ts    = time.strftime('%H:%M:%S')
    color = _ANSI.get(level, _ANSI['INFO'])
    prefix = f'[Hunt {idx}/{total}]' if (idx is not None and total) else '[Hunt]'
    tpart  = f' "{title}"' if title else ''
    # Truncate very long messages in terminal but save full HTML to file
    display_msg = msg[:300] + '…' if len(msg) > 300 else msg
    print(f'{color}{ts} {prefix}{tpart} {display_msg}{_RESET}', flush=True)
    if body.get('html'):
        log_dir = ROOT / 'data' / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        fname = log_dir / f'chatbot_debug_{time.strftime("%H%M%S")}.html'
        fname.write_text(body['html'], encoding='utf-8')
        print(f'{_ANSI["INFO"]}{ts} {prefix} HTML saved → {fname.name}{_RESET}', flush=True)


class H(BaseHTTPRequestHandler):
    def _guard(self):
        origin = self.headers.get("Origin", "")
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:          # DNS-rebinding guard
            return False
        if self.path.startswith("/hunt_log") or self.path.startswith("/save_debug") \
                or self.path.startswith("/chatbot_question") or self.path.startswith("/chatbot_answer") \
                or self.path.startswith("/profiles") or self.path.startswith("/active_profile") \
                or self.path.startswith("/switch_profile") or self.path.startswith("/active_profile_data"):
            return True
        if origin and not origin.startswith("chrome-extension://"):  # web pages may not read profile
            return False
        return True

    def _send(self, code, obj, cors=False):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        """CORS preflight for /hunt_log (called from naukri.com page context)."""
        if not self.headers.get("Host", "") in ALLOWED_HOSTS:
            self.send_response(403); self.end_headers(); return
        if self.path.startswith("/hunt_log") or self.path.startswith("/save_debug") \
                or self.path.startswith("/chatbot_question") or self.path.startswith("/chatbot_answer"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
        else:
            self.send_response(405); self.end_headers()

    def do_GET(self):
        if not self._guard():
            return self._send(403, {"error": "forbidden"})
        if self.path.startswith("/health"):
            return self._send(200, {"ok": True})
        if self.path.startswith("/chatbot_answer"):
            from urllib.parse import parse_qs, urlparse as _up
            qid = parse_qs(_up(self.path).query).get("id", [""])[0]
            answer = get_chatbot_answer(qid) if qid else None
            return self._send(200, {"answer": answer}, cors=True)
        if self.path.startswith("/profiles"):
            profiles, active = list_profiles()
            return self._send(200, {"profiles": profiles, "active": active})
        if self.path.startswith("/active_profile_data"):
            pdir = active_profile_dir()
            try:
                data = json.loads((pdir / "profile.json").read_text(encoding="utf-8"))
            except Exception:
                data = {}
            return self._send(200, data)
        if self.path.startswith("/active_profile"):
            _, active = list_profiles()
            return self._send(200, {"active": active})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard():
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        try:
            if self.path.startswith("/context"):
                return self._send(200, build_context(body.get("urls", []), body.get("page_text", "")))
            if self.path.startswith("/report"):
                return self._send(200, {"saved": save_report(body)})
            if self.path.startswith("/learn"):
                return self._send(200, {"learned": save_learned(body)})
            if self.path.startswith("/applied"):
                return self._send(200, {"applied": mark_applied(body)})
            if self.path.startswith("/chatbot_question"):
                return self._send(200, {"id": save_chatbot_question(body)}, cors=True)
            if self.path.startswith("/hunt_log"):
                hunt_log(body)
                return self._send(200, {"ok": True}, cors=True)
            if self.path.startswith("/save_debug"):
                hunt_log(body)   # also prints truncated msg
                return self._send(200, {"ok": True}, cors=True)
            if self.path.startswith("/switch_profile"):
                name = str(body.get("name", ""))
                ok = switch_profile(name)
                if ok:
                    print(f"[profile] switched to: {name}", flush=True)
                return self._send(200 if ok else 404, {"ok": ok, "active": name if ok else ""})
        except Exception as e:  # keep the server alive, report the error to the extension
            return self._send(500, {"error": repr(e)})
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write("[jobfill] " + (fmt % args) + "\n")


if __name__ == "__main__":
    print("=" * 55)
    print(f"  JobFill server  →  http://127.0.0.1:{PORT}")
    print(f"  claude CLI      →  {CLAUDE_CMD}")
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        print(f"  active profile  →  {cfg.get('active_profile', '(none)')}")
    except Exception:
        pass
    print("=" * 55)
    print("  Watching for chatbot questions from the extension…")
    print("  Colors:  \033[36mcyan\033[0m = question in  |  \033[32mgreen\033[0m = answer out  |  \033[31mred\033[0m = error")
    print("=" * 55)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError as e:
        print(f"\n\033[31m[ERROR] Cannot bind to port {PORT}: {e}\033[0m")
        print(f"\033[31m        Another server is already running. Kill it first:\033[0m")
        print(f"\033[31m        taskkill /F /IM python.exe\033[0m")
        sys.exit(1)
    srv.serve_forever()
