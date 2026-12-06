"""Loads and validates the applicant profile from profile.yaml."""
import yaml
from pathlib import Path


class Profile:
    def __init__(self, data: dict):
        self.data = data

    @classmethod
    def load(cls, path: str = "profile.yaml") -> "Profile":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(
                f"{path} not found. Copy profile.yaml and fill in your real details first."
            )
        with p.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
        cls._validate(data)
        return cls(data)

    @staticmethod
    def _validate(data: dict):
        required_blocking = [
            "total_experience_years",
            "notice_period_days",
            "current_ctc_lpa",
            "expected_ctc_lpa",
            "resume_file_name",
        ]
        missing = [k for k in required_blocking if data.get(k) in (None, "")]
        if missing:
            raise ValueError(
                "profile.yaml is missing required fields before this can run safely: "
                + ", ".join(missing)
                + ". These gate real screening questions — fill them in with your real numbers."
            )

    def __getattr__(self, item):
        if item in self.data:
            return self.data[item]
        raise AttributeError(item)

    def catchup_freshness_days(self, source: str, log_file: str = "applications_log.csv",
                               buckets: tuple | None = None) -> int:
        """job_freshness_days, stretched back to cover every day since the last
        run on `source` (from applications_log.csv), so a gap of several days
        without running never skips the jobs posted in between. Capped at 30.
        `buckets` rounds up to the values a site accepts (Naukri: 1/3/7/15/30)."""
        import csv
        from datetime import datetime
        cache = self.__dict__.setdefault("_catchup_cache", {})
        key = (source, log_file, buckets)
        if key in cache:
            return cache[key]
        cache[key] = self._catchup(source, log_file, buckets, csv, datetime)
        return cache[key]

    def _catchup(self, source, log_file, buckets, csv, datetime) -> int:
        days = int(self.data.get("job_freshness_days") or 3)
        last = ""
        try:
            with open(log_file, newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    if row.get("source") == source and (row.get("timestamp") or "") > last:
                        last = row["timestamp"]
        except OSError:
            pass
        if last:
            try:
                gap = (datetime.now() - datetime.fromisoformat(last[:19])).days + 2
                days = max(days, gap)
            except ValueError:
                pass
        days = min(days, 30)
        if buckets:
            days = next((b for b in sorted(buckets) if b >= days), max(buckets))
        return days

    def answer_library(self) -> dict:
        """Common recurring screening-question answers, pre-computed once."""
        d = self.data
        return {
            "years_experience": str(d["total_experience_years"]),
            "notice_period": (
                "Immediately available" if d.get("immediately_available")
                else f"{d['notice_period_days']} days"
            ),
            "current_ctc": (
                "Prefer to discuss" if d["ctc_disclosure_policy"] == "negotiable"
                else f"{d['current_ctc_lpa']} LPA"
            ),
            "expected_ctc": (
                "Negotiable" if d["ctc_disclosure_policy"] == "negotiable"
                else f"{d['expected_ctc_lpa']} LPA" + (" (negotiable)" if d.get("expected_ctc_negotiable") else "")
            ),
            "current_city": d["current_city"],
            "relocate": "Yes" if d.get("relocate_cities") else "No",
            "night_shift": "Yes" if d.get("night_shift_ok") else "No",
            "weekend_work": "Yes" if d.get("weekend_ok") else "No",
        }
