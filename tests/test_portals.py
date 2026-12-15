"""Job portals (blocked_portals.json) are never a company: not stored, not
scanned, and a portal's job link never passes as a company's job."""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from jobradar.portals import is_portal_company, is_portal_url, FILE
from jobradar.store import Store
from jobradar.companies import config_companies, import_file
from jobradar.main import passes_filters

data = json.loads(FILE.read_text(encoding="utf-8"))
assert {"domains", "names", "allow"} <= set(data)

# --- sites and their subdomains; an allowed careers site stays readable --------
assert is_portal_url("https://builtin.com/job/jr-fullstack-software-engineer/12977034")
assert is_portal_url("https://in.indeed.com/viewjob?jk=1")
assert is_portal_url("wellfound.com/company/tooljet/jobs")
assert not is_portal_url("https://careers.linkedin.com/")          # LinkedIn's own jobs
assert not is_portal_url("https://notbuiltin.com/careers")         # a different site
assert not is_portal_url("https://jobs.lever.co/razorpay")
assert not is_portal_url("")

# --- a company: by careers link, page slug, domain, or exact blocked name -----
assert is_portal_company({"name": "Truva", "board": "page", "slug": "https://builtin.com/jobs",
                          "careers_url": "https://builtin.com/jobs"})
assert is_portal_company({"name": "Built In", "board": "greenhouse", "slug": "builtin",
                          "careers_url": "https://job-boards.greenhouse.io/builtin"})
assert not is_portal_company({"name": "Built In Kitchens", "board": "lever", "slug": "builtinkitchens"})
# its own careers site is allowed even though its main domain is a blocked site
assert not is_portal_company({"name": "OLX India", "board": "page", "slug": "https://careers.olx.in/",
                              "careers_url": "https://careers.olx.in/", "domain": "olx.in"})
# a portal company's own board still goes: the domain says what it is
assert is_portal_company({"name": "WorkIndia", "board": "keka", "slug": "workindia",
                          "careers_url": "https://workindia.keka.com/careers", "domain": "workindia.in"})
assert not is_portal_company({"name": "Razorpay", "board": "lever", "slug": "razorpay",
                              "careers_url": "https://jobs.lever.co/razorpay"})

# --- never stored, by any import; never handed to a scan ---------------------
d = Path(tempfile.mkdtemp())
s = Store(d / "t.db")
(d / "c.json").write_text(json.dumps([
    {"name": "Truva", "board": "page", "slug": "https://builtin.com/jobs", "careers_url": "https://builtin.com/jobs"},
    {"name": "Built In", "board": "greenhouse", "slug": "builtin"},
    {"name": "Fynd", "board": "keka", "slug": "fynd"},
]), encoding="utf-8")
got = import_file(d / "c.json", s)
assert got["added"] == 1 and got["blocked"] == 2, got
assert [c["name"] for c in s.companies()] == ["Fynd"]
assert s.upsert_company({"name": "Fynd", "careers_url": "https://www.naukri.com/fynd-jobs"}) == "blocked"
assert s.companies()[0]["careers_url"] == "https://fynd.keka.com/careers"   # not repointed at a portal
# a portal row left over from before the list still never reaches a scan
s.db.execute("INSERT INTO companies (name, board, slug, careers_url, enabled, added_at) "
             "VALUES ('Old Portal', 'page', 'https://cutshort.io/jobs', 'https://cutshort.io/jobs', 1, 0)")
assert [c["name"] for c in config_companies(s)] == ["Fynd"]

# --- a careers page's link to a portal is not the company's job; feeds are ----
f = {"blocked_companies": [], "title_include": ["engineer"], "max_required_years": 0}
job = {"company": "Truva", "title": "Software Engineer", "location": "Bengaluru", "source": "page",
       "url": "https://builtin.com/job/jr-fullstack-software-engineer/12977034", "description": ""}
assert not passes_filters(job, f, check_experience=False)
feed = {**job, "company": "Acme", "source": "remotive", "url": "https://remotive.com/remote-jobs/x-1"}
assert passes_filters(feed, f, check_experience=False) == passes_filters(
    {**feed, "url": "https://acme.com/jobs/1"}, f, check_experience=False)
print("ok")
