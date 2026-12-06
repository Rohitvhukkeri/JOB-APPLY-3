"""
Remembers which job IDs each site's search already showed you, across runs
(seen_jobs.json, kept for KEEP_DAYS days).

Why: searches are sorted newest-first and cover the last few days, so most of
page 1 and 2 of every term is jobs an earlier run already looked at. Without
this memory each run re-loads those pages and burns the daily search budget
before reaching anything new. With it, a page whose jobs were all seen before
means "nothing new for this term today" and the term is dropped after one
search instead of four.
"""
import json
from datetime import date, timedelta
from pathlib import Path

FILE = Path(__file__).resolve().parent.parent / "seen_jobs.json"
KEEP_DAYS = 14


def _read() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class SeenJobs:
    def __init__(self, site: str):
        self.site = site
        cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
        self.ids = {k: v for k, v in (_read().get(site) or {}).items() if v >= cutoff}
        self.before_this_run = len(self.ids)

    def __contains__(self, job_id) -> bool:
        return job_id in self.ids

    def __len__(self) -> int:
        return len(self.ids)

    def add(self, job_id):
        if job_id and job_id not in self.ids:
            self.ids[job_id] = date.today().isoformat()
            self._save()

    def discard(self, job_id):
        """Un-marks a job that was never actually looked at (run stopped first)."""
        if self.ids.pop(job_id, None) is not None:
            self._save()

    # ------------------------------------------------ how deep each search got
    # A run that stops on the daily budget leaves a search half-read (pages 1-2
    # done, page 3 never loaded). Next time page 1 is all "seen", which used to
    # drop the term -- so page 3 was never reached. Remembering the deepest page
    # lets the next run jump straight past what it already read.

    def _pages(self) -> dict:
        if not hasattr(self, "_page_state"):
            cutoff = (date.today() - timedelta(days=7)).isoformat()
            raw = _read().get(f"{self.site}:pages") or {}
            self._page_state = {k: v for k, v in raw.items() if (v.get("date") or "") >= cutoff}
        return self._page_state

    def resume_page(self, term: str) -> int:
        """Deepest page an unfinished earlier run read for this term (0 = none,
        or the term was read to the end)."""
        s = self._pages().get(term) or {}
        return 0 if s.get("done") else int(s.get("page") or 0)

    def resume_today(self, term: str) -> int:
        """Like resume_page, but only for a run earlier TODAY -- so few new jobs
        have been posted since that a re-run can skip straight past those pages
        without spending a search on page 1 first."""
        s = self._pages().get(term) or {}
        return self.resume_page(term) if s.get("date") == date.today().isoformat() else 0

    def reached_page(self, term: str, page: int):
        s = self._pages().setdefault(term, {"page": 0})
        s.update(page=max(int(s.get("page") or 0), page), date=date.today().isoformat(), done=False)
        self._save()

    def finished(self, term: str):
        """The term was read until nothing new was left -- nothing to resume."""
        self._pages()[term] = {"page": 0, "date": date.today().isoformat(), "done": True}
        self._save()

    def _save(self):
        data = _read()
        data[self.site] = self.ids
        if hasattr(self, "_page_state"):
            data[f"{self.site}:pages"] = self._page_state
        try:
            FILE.write_text(json.dumps(data), encoding="utf-8")
        except OSError as e:
            print(f"  (couldn't save {FILE.name}: {e})")
