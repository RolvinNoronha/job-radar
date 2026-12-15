"""The web app scans and emails on its own while it is open (start.bat): a
round is due at start and then every auto_email.every_hours, and a round
scans first, then emails only what is new."""
import json, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jobradar.web.server as srv
from jobradar.store import Store

FAKE = [{"id": f"a{i}", "company": "Acme", "title": f"Engineer {i}", "url": "u",
         "location": "Remote", "posted_at": None, "source": "greenhouse",
         "description": "python react", "domain": "acme.com"} for i in range(3)]
srv.sources.fetch_company = lambda entry: (FAKE, None)
srv.sources.discover = lambda q, n: ([], [])
conf = {
    "companies": [{"name": "Acme", "board": "greenhouse", "slug": "acme"}],
    "discovery": {"enabled": False},
    "filters": {},
    "llm": {"provider": "none"},
    "resume_path": "resume.example.txt",
}
srv.cfg = lambda: conf
tmp = Path(tempfile.mkdtemp())
srv.store = lambda: Store(tmp / "t.db")
srv.AUTO_FILE = tmp / ".auto_email.json"
logged = []
srv._log = logged.append                  # keep the real jobradar.log clean

# --- when a round is due -----------------------------------------------------
assert srv._auto_every() == 2, "2 hours when config.yaml does not say"
assert srv._auto_due(), "the first round runs as soon as the app starts"
srv.AUTO_FILE.write_text(json.dumps({"last": time.time()}))
assert not srv._auto_due(), "a restart soon after a round does not scan again"
srv.AUTO_FILE.write_text(json.dumps({"last": time.time() - 2 * 3600 - 1}))
assert srv._auto_due(), "due again after every_hours"
conf["auto_email"] = {"every_hours": 0}
assert not srv._auto_due(), "0 turns it off"
del conf["auto_email"]
srv.AUTO_FILE.write_text("not json")
assert srv._auto_due(), "a broken file counts as never run"
print("auto email timing PASS")

# --- a round scans, then emails only new openings ---------------------------------
calls = []
def fake_digest(c, s, days, dry_run, new_only=False):
    # the scan has finished and saved its jobs before the email goes out
    calls.append({"new_only": new_only, "dry_run": dry_run, "scanning": srv._state["scanning"],
                  "jobs": s.stats()["total"]})
    return "Sent to you: 3 shown of 3 new, 0 closed."
srv.cmd_digest = fake_digest

out = srv._auto_round()
assert out.startswith("Sent"), out
assert calls == [{"new_only": True, "dry_run": False, "scanning": False, "jobs": 3}], calls
assert srv._state["scanning"] is False, "scanning flag must reset"
assert "auto: scanning" in logged, logged
print("auto email round PASS")
