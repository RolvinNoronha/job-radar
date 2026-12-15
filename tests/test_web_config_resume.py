"""Tests for UI config editing and resume upload onto the compute instance."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import jobradar.main as main_mod
import jobradar.web.server as srv
from jobradar.store import Store


def run():
    tmp = Path(tempfile.mkdtemp())
    (tmp / "companies.json").write_text("[]", encoding="utf-8")
    (tmp / "config.yaml").write_text(
        """email:
  to: user@example.com
  from: user@example.com
resume_path: resume.txt
companies_file: companies.json
skills:
  top: [Python, FastAPI]
  good: [Docker]
filters:
  max_required_years: 2
  locations: [india]
  roles:
    - name: Backend
      priority: 1
      bonus: 3
      match: [backend, python developer]
  title_exclude: [senior]
  title_exclude_words: [intern]
  blocked_companies: [tcs]
  skill_match:
    enabled: true
    min_skills: 3
candidate_notes: Initial notes
discovery:
  enabled: true
  queries: [backend engineer]
llm:
  provider: none
  model: ""
  min_score: 6
  daily_token_limit: 50000
prune_after_days: 7
expire_after_days: 45
auto_email:
  every_hours: 2
""",
        encoding="utf-8",
    )
    (tmp / "resume.txt").write_text(
        "Alice Dev\nBengaluru, India\n\nEXPERIENCE\nBackend Engineer  Jan 2025 - Present\nAcme Corp\n"
        "• Built REST APIs with Python and FastAPI\n\nTECHNICAL SKILLS\nPython, FastAPI, Docker\n",
        encoding="utf-8",
    )

    real_srv_root, real_main_root = srv.ROOT, main_mod.ROOT
    real_profile_cache = main_mod.PROFILE_CACHE
    real_store_fn = srv.store
    try:
        srv.ROOT = tmp
        main_mod.ROOT = tmp
        main_mod.PROFILE_CACHE = tmp / ".resume_profile.json"
        srv.store = lambda: Store(tmp / "test.db")
        client = TestClient(srv.app)

        # 1. GET /api/config returns editable fields
        r = client.get("/api/config")
        assert r.status_code == 200, r.text
        c = r.json()
        assert c["skills"]["top"] == ["Python", "FastAPI"]
        assert c["filters"]["max_required_years"] == 2
        assert c["prune_after_days"] == 7
        assert c["storage_backend"] == "sqlite"

        # 2. PUT /api/config updates skills, experience, roles, notes, and preserves email
        r = client.put(
            "/api/config",
            json={
                "candidate_notes": "Looking for Node.js & PostgreSQL backend roles (0-1 yrs)",
                "skills_top": ["Node.js", "TypeScript", "PostgreSQL"],
                "skills_good": ["Git", "Linux"],
                "max_required_years": 1,
                "locations": ["bengaluru", "remote"],
                "roles": [
                    {"name": "Backend", "priority": 1, "bonus": 3, "match": ["backend", "node.js"]},
                    {"name": "Full Stack", "priority": 2, "bonus": 2, "match": ["full stack"]},
                ],
                "prune_after_days": 7,
            },
        )
        assert r.status_code == 200, r.text
        updated = r.json()["config"]
        assert updated["skills"]["top"] == ["Node.js", "TypeScript", "PostgreSQL"]
        assert updated["filters"]["max_required_years"] == 1
        assert updated["filters"]["locations"] == ["bengaluru", "remote"]
        assert len(updated["filters"]["roles"]) == 2
        assert srv._raw_config()["email"]["to"] == "user@example.com"

        # 3. POST /api/resume uploads file onto the compute instance and invalidates cache
        # Populate profile cache first with old resume
        p1 = client.get("/api/profile").json()
        assert p1["name"] == "Alice Dev", p1

        new_resume = (
            "Bob Builder\nPune, India\n\nEXPERIENCE\nSoftware Engineer  May 2025 - Present\nBeta Labs\n"
            "• Built Node.js and PostgreSQL microservices\n\nTECHNICAL SKILLS\nNode.js, TypeScript, PostgreSQL\n"
        ).encode("utf-8")
        r = client.post(
            "/api/resume",
            files={"file": ("../Bob Resume!.txt", new_resume, "text/plain")},
        )
        assert r.status_code == 200, r.text
        up = r.json()
        assert up["resume_path"] == "resumes/Bob_Resume.txt", up
        assert (tmp / "resumes" / "Bob_Resume.txt").is_file()
        assert up["profile"]["name"] == "Bob Builder", up["profile"]

        # Subsequent GET /api/profile reflects the newly uploaded resume, not stale cache
        p2 = client.get("/api/profile").json()
        assert p2["name"] == "Bob Builder", p2
        assert p2["resume_path"] == "resumes/Bob_Resume.txt"

        # Invalid extension is rejected
        bad = client.post("/api/resume", files={"file": ("virus.exe", b"MZ", "application/octet-stream")})
        assert bad.status_code == 400, bad.text

        print("web config and resume upload tests PASS")
    finally:
        srv.ROOT = real_srv_root
        main_mod.ROOT = real_main_root
        main_mod.PROFILE_CACHE = real_profile_cache
        srv.store = real_store_fn


run()
