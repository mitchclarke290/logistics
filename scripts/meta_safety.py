"""Guards shared by the Meta copy and reconcile scripts.

No network on import. Graph.call is the only HTTP path, and it refuses to
create anything that is not PAUSED.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

GRAPH_VERSION = "v25.0"
BASE_URL = f"https://graph.facebook.com/{GRAPH_VERSION}"
PLAN_TTL_SECONDS = 24 * 60 * 60
PAGE_SAFETY_CAP = 500
RATE_LIMIT_CODES = {4, 17, 613, 80000, 80001, 80002, 80003, 80004, 80005, 80006, 80008}

# Closed, disabled, or pending-closure. Creates against these fail or land
# somewhere Mitchell cannot use.
UNWRITABLE_ACCOUNT_STATUSES = {2, 100, 101, 202}

ENGAGEMENT_SUBTYPES = {
    "ENGAGEMENT",
    "VIDEO",
    "IG_BUSINESS",
    "IG_BUSINESS_EVENTS",
    "IG_PARTNERSHIP_ADS_ENGAGEMENT",
}
ENGAGEMENT_NAME_HINTS = (
    "engagement",
    "video view",
    "3 sec view",
    "thruplay",
    "instagram",
    "page engagers",
    "video engagers",
)

_TOKEN_RE = re.compile(r"EA[A-Za-z0-9]{20,}")
_TOKEN_QUERY_RE = re.compile(r"(access_token=)[^&\s]+", re.IGNORECASE)


def redact(value) -> str:
    text = str(value)
    text = _TOKEN_RE.sub("[redacted]", text)
    text = _TOKEN_QUERY_RE.sub(r"\1[redacted]", text)
    return text


def strip_access_token(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [
        (key, val)
        for key, val in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "access_token"
    ]
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
    )


def normalize_act(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise SystemExit("Missing Meta ad account id")
    lowered = raw.lower()
    if "-" in raw or lowered.startswith("customers/") or "google" in lowered:
        raise SystemExit(
            f"Refusing {raw!r}. Meta copies only accept an act_ id on both sides."
        )
    if raw.startswith("act_"):
        digits = raw[4:]
        if not digits.isdigit():
            raise SystemExit(f"Not a Meta ad account id: {value}")
        return raw
    if not raw.isdigit():
        raise SystemExit(f"Not a Meta ad account id: {value}")
    return "act_" + raw


def require_distinct_accounts(source: str, dest: str) -> None:
    if source == dest:
        raise SystemExit("Source and destination ad accounts must differ")


def norm_name(name) -> str:
    text = (name or "").replace("\u00a0", " ").strip()
    prefix = "[Migrated] "
    while text.startswith(prefix):
        text = text[len(prefix):].strip()
    return " ".join(text.split())


def is_engagement_audience(aud: dict) -> bool:
    subtype = (aud.get("subtype") or "").upper()
    name = (aud.get("name") or "").lower()
    if subtype in ENGAGEMENT_SUBTYPES:
        return True
    return any(hint in name for hint in ENGAGEMENT_NAME_HINTS)


REMOVED_TARGETING_FIELDS = {"targeting_optimization"}


def sanitize_targeting(targeting):
    """Drop targeting fields Meta has removed. Leaving them makes the ad set create fail."""
    if isinstance(targeting, dict):
        for key in list(targeting):
            if key in REMOVED_TARGETING_FIELDS:
                targeting.pop(key, None)
            else:
                sanitize_targeting(targeting[key])
    elif isinstance(targeting, list):
        for item in targeting:
            sanitize_targeting(item)
    return targeting


def special_ad_categories(value) -> list:
    categories = list(value or [])
    if not categories:
        return ["NONE"]
    return categories


def reject_unpaused(payload) -> None:
    if not isinstance(payload, dict):
        return
    status = payload.get("status")
    if status is not None and status != "PAUSED":
        raise RuntimeError(f"Refusing to create an object with status {status}")


def _parse_meta_time(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Meta often sends offsets as -0400 rather than -04:00.
    if re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def lifetime_window(start_time, end_time, now=None):
    """Return start/end strings safe to send for a lifetime-budget ad set.

    A start already in the past is omitted so Meta does not reject the create.
    A flight that has already ended raises, because copying it would publish
    an ad set that can never deliver.
    """
    now = now or datetime.now(timezone.utc)
    start = _parse_meta_time(start_time)
    end = _parse_meta_time(end_time)
    if end is not None and end <= now:
        raise ValueError("lifetime budget end_time is already past")
    use_start = start_time if start is not None and start > now else None
    use_end = end_time if end is not None else None
    return use_start, use_end


def ownership_problems(rows_by_id: dict, ad_ids, source_act: str):
    source_num = source_act.replace("act_", "", 1)
    problems = []
    owned = {}
    for ad_id in ad_ids:
        row = rows_by_id.get(ad_id)
        if row is None:
            problems.append(f"{ad_id}: not returned by Meta")
            continue
        if isinstance(row, dict) and row.get("error"):
            message = row["error"].get("message", row["error"])
            problems.append(f"{ad_id}: {redact(message)}")
            continue
        account_id = str((row or {}).get("account_id") or "")
        if account_id != source_num:
            owner = f"act_{account_id}" if account_id else "unknown account"
            problems.append(f"{ad_id}: belongs to {owner}, not {source_act}")
            continue
        owned[ad_id] = row
    return owned, problems


def mapping_is_stale(row, dest_account_num: str) -> bool:
    """True when a resumed destination id is missing or belongs to another account.

    Permission errors keep the mapping. Dropping those would create duplicates
    on the next confirm.
    """
    if not isinstance(row, dict) or not row:
        return True
    error = row.get("error") or {}
    if error:
        code = error.get("code")
        message = str(error.get("message") or "").lower()
        return code in (100, 803) or "does not exist" in message or "unsupported get" in message
    account_id = str(row.get("account_id") or "")
    if account_id and account_id != dest_account_num:
        return True
    return not row.get("id")


def account_is_writable(status) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return True
    return code not in UNWRITABLE_ACCOUNT_STATUSES


def dedupe_ids(ad_ids) -> list:
    seen = []
    for item in ad_ids:
        text = str(item).strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def pair_slug(source: str, dest: str) -> str:
    return f"{source}__{dest}"


def plan_digest(ad_ids) -> str:
    body = "\n".join(sorted(dedupe_ids(ad_ids)))
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def plan_path(runs_dir, kind: str, source: str, dest: str, ad_ids) -> str:
    name = f"{kind}-{pair_slug(source, dest)}-{plan_digest(ad_ids)}.json"
    return os.path.join(runs_dir, "plans", name)


def state_path(runs_dir, kind: str, source: str, dest: str) -> str:
    return os.path.join(runs_dir, "state", f"{kind}-{pair_slug(source, dest)}.json")


def write_plan(path, kind, source, dest, ad_ids, source_name, dest_name, gaps=None):
    now = time.time()
    payload = {
        "tool": kind,
        "source": source,
        "dest": dest,
        "source_name": source_name,
        "dest_name": dest_name,
        "ad_ids": sorted(dedupe_ids(ad_ids)),
        "gaps": sorted(dedupe_ids(gaps if gaps is not None else ad_ids)),
        "created_epoch": now,
        "expires_epoch": now + PLAN_TTL_SECONDS,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(payload, handle, indent=2)
    return payload


def require_plan(path, kind, source, dest, ad_ids, now=None):
    """Refuse a confirm when this exact move has no fresh dry-run plan."""
    now = time.time() if now is None else now
    expected_ids = sorted(dedupe_ids(ad_ids))
    if not os.path.exists(path):
        raise SystemExit(
            "No dry-run plan for this source, destination, and ad list. "
            "Run the same command without --confirm first. Nothing was created."
        )
    try:
        with open(path) as handle:
            plan = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Could not read the dry-run plan ({exc}). Nothing was created.")
    if (
        plan.get("tool") != kind
        or plan.get("source") != source
        or plan.get("dest") != dest
        or plan.get("ad_ids") != expected_ids
    ):
        raise SystemExit(
            "Dry-run plan does not match this source, destination, and ad list. "
            "Nothing was created."
        )
    expires = plan.get("expires_epoch") or 0
    if expires < now:
        raise SystemExit(
            "Dry-run plan is older than 24 hours. Run it again before --confirm. "
            "Nothing was created."
        )
    return plan


def unexpected_gaps(plan, gap_ids) -> list:
    allowed = set(plan.get("gaps") or [])
    return [ad_id for ad_id in gap_ids if ad_id not in allowed]


def compatible_state(saved, source, dest) -> bool:
    return (
        isinstance(saved, dict)
        and isinstance(saved.get("map"), dict)
        and saved.get("source") == source
        and saved.get("dest") == dest
    )


def pick_unique(matches: list):
    """Choose one destination object, or return the ambiguous list.

    Imported rows (no [Migrated] prefix) win over script copies. Two remaining
    candidates is ambiguous: the caller must not create and must not guess.
    """
    if not matches:
        return None, []
    imported = [row for row in matches if not (row.get("name") or "").startswith("[Migrated] ")]
    pool = imported or list(matches)
    if len(pool) == 1:
        return pool[0], []
    return None, pool


def creative_name_fallbacks(ad_name):
    """Exact name, then the same name without a trailing headline variant."""
    name = norm_name(ad_name)
    seen = set()

    def emit(value):
        value = (value or "").strip()
        if value and value not in seen:
            seen.add(value)
            yield value

    yield from emit(name)
    stripped = re.sub(r"\s*-\s*H\d+$", "", name).strip()
    yield from emit(stripped)


class Graph:
    def __init__(self, token: str, dry_run: bool):
        self.dry_run = dry_run
        self.session = requests.Session()
        self.auth = {"Authorization": f"Bearer {token}"}
        self.json_headers = {**self.auth, "Content-Type": "application/json"}
        self._dummy = 0

    def _dummy_id(self) -> str:
        self._dummy += 1
        return f"dummy_{self._dummy}"

    def _throttle(self, response) -> None:
        usage_header = response.headers.get("x-business-use-case-usage") or response.headers.get("x-app-usage")
        if not usage_header:
            return
        try:
            usage_data = json.loads(usage_header)
        except json.JSONDecodeError:
            return
        percentages = []

        def extract(obj):
            if isinstance(obj, dict):
                for key, val in obj.items():
                    if key in ("call_count", "total_cputime", "total_time"):
                        try:
                            percentages.append(int(val))
                        except (TypeError, ValueError):
                            pass
                    else:
                        extract(val)
            elif isinstance(obj, list):
                for item in obj:
                    extract(item)

        extract(usage_data)
        max_usage = max(percentages) if percentages else 0
        if max_usage > 90:
            print(f"\n⚠️ API Usage at {max_usage}%. Pausing for 2 minutes...")
            time.sleep(120)
        elif max_usage > 75:
            print(f"\n⚠️ API Usage at {max_usage}%. Pausing for 30 seconds...")
            time.sleep(30)

    def call(self, method, endpoint, payload=None, form=None, params=None, retries=3, dry_run_result=None, read_batch=False):
        reject_unpaused(payload)
        if read_batch:
            self._assert_read_batch(form)
        endpoint = endpoint or ""
        if endpoint.startswith("?"):
            url = BASE_URL + "/" + endpoint
        elif endpoint.startswith("http"):
            url = strip_access_token(endpoint)
        else:
            url = f"{BASE_URL}/{endpoint.lstrip('/')}"

        last_error = None
        for attempt in range(retries):
            if method == "POST" and self.dry_run and not read_batch:
                if form and "copy_from" in form:
                    label = "Copy media asset"
                elif form and "adaccounts" in form:
                    label = "Share audience"
                elif payload:
                    label = payload.get("name", "Object (No Name)")
                else:
                    label = ""
                print(f"   [DRY RUN] Would POST to {endpoint.split('?')[0]} -> {label}")
                return dry_run_result if dry_run_result is not None else {"id": self._dummy_id()}

            try:
                if form is not None:
                    response = self.session.request(
                        method, url, headers=self.auth, data=form, params=params, timeout=60
                    )
                else:
                    response = self.session.request(
                        method, url, headers=self.json_headers, json=payload, params=params, timeout=60
                    )
            except (requests.Timeout, requests.ConnectionError) as exc:
                backoff = 5 * (attempt + 1)
                print(f"\n⚠️ Network error on attempt {attempt + 1} ({redact(exc)}). Retrying in {backoff}s...")
                time.sleep(backoff)
                continue

            self._throttle(response)

            if response.status_code != 200:
                try:
                    error_data = response.json().get("error", {})
                except ValueError:
                    error_data = {"message": response.text[:500]}
                error_code = error_data.get("code")
                safe_error = redact(error_data)
                last_error = safe_error

                if response.status_code == 429 or error_code in RATE_LIMIT_CODES:
                    wait_minutes = (error_data.get("error_data") or {}).get("estimated_time_to_regain_access", 0)
                    sleep_seconds = (wait_minutes * 60) if wait_minutes and wait_minutes > 0 else 300
                    print(f"\n⛔ Rate limit hit on attempt {attempt + 1}. Waiting {sleep_seconds}s...")
                    time.sleep(sleep_seconds)
                    continue

                # Code 100 is a rejected parameter. Meta sometimes returns it as HTTP 500.
                if response.status_code >= 500 and error_code not in {1, 100, 190, 200}:
                    backoff = 5 * (attempt + 1)
                    print(f"\n⚠️ Server error {response.status_code} on attempt {attempt + 1}. Retrying in {backoff}s...")
                    time.sleep(backoff)
                    continue

                where = endpoint.split("?")[0] or "/"
                print(f"API Error ({response.status_code}) at {where}: {safe_error}")
                raise RuntimeError(f"API error {response.status_code}: {safe_error}")

            return response.json()

        where = (endpoint or "").split("?")[0] or "/"
        detail = f": {last_error}" if last_error else ""
        raise RuntimeError(f"Failed after {retries} attempts: {where}{detail}")

    @staticmethod
    def _assert_read_batch(form):
        if not isinstance(form, dict) or "batch" not in form:
            raise RuntimeError("Read batch is missing its request list")
        operations = json.loads(form["batch"])
        if not operations:
            raise RuntimeError("Read batch is empty")
        for operation in operations:
            if operation.get("method") != "GET":
                raise RuntimeError("Refusing a batch request that is not a read")

    def batch_get(self, ids, fields, chunk=50):
        """Read many nodes in one HTTP call. The deprecated ?ids= lookup is not used."""
        found = {}
        wanted = dedupe_ids(ids)
        for start in range(0, len(wanted), chunk):
            part = wanted[start:start + chunk]
            operations = []
            for item in part:
                query = urllib.parse.urlencode({"fields": fields})
                operations.append({"method": "GET", "relative_url": f"{item}?{query}"})
            payload = self.call(
                "POST",
                "",
                form={"batch": json.dumps(operations), "include_headers": "false"},
                read_batch=True,
            )
            if not isinstance(payload, list):
                raise RuntimeError(f"Batch read failed: {redact(payload)}")
            for item, entry in zip(part, payload):
                try:
                    body = json.loads(entry.get("body") or "{}")
                except (TypeError, json.JSONDecodeError):
                    body = {"error": {"message": "Batch entry was not JSON"}}
                if entry.get("code") != 200:
                    error = body.get("error", body) if isinstance(body, dict) else {"message": body}
                    found[item] = {"error": error}
                elif isinstance(body, dict):
                    found[item] = body
                else:
                    found[item] = {"error": {"message": "Batch entry was not an object"}}
        return found

    def paged_get(self, endpoint, params=None, page_size=200):
        results = []
        params = dict(params or {})
        params.setdefault("limit", page_size)
        next_url = None
        pages = 0
        while True:
            if pages >= PAGE_SAFETY_CAP:
                raise RuntimeError(
                    f"Destination inventory for {endpoint} is still paging after {PAGE_SAFETY_CAP} pages. "
                    "Refusing to continue, because a partial inventory can create duplicates."
                )
            for attempt in range(4):
                if next_url:
                    response = self.session.get(
                        strip_access_token(next_url), headers=self.auth, timeout=60
                    )
                else:
                    response = self.session.get(
                        f"{BASE_URL}/{endpoint.lstrip('/')}",
                        headers=self.auth,
                        params=params,
                        timeout=60,
                    )
                self._throttle(response)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise RuntimeError(f"Paged GET failed for {endpoint}: {redact(exc)}")
                err = data.get("error")
                if not err:
                    break
                code = err.get("code")
                if response.status_code == 429 or code in RATE_LIMIT_CODES:
                    wait = 60 * (attempt + 1)
                    print(f"\n⛔ Rate limit on paged GET. Waiting {wait}s...")
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"Paged GET failed for {endpoint}: {redact(err)}")
            else:
                raise RuntimeError(f"Paged GET rate-limited for {endpoint}")

            results.extend(data.get("data", []))
            raw_next = (data.get("paging") or {}).get("next")
            next_url = strip_access_token(raw_next) if raw_next else None
            pages += 1
            if not next_url:
                break
        return results


def read_ad_ids(ad_id_args, ad_ids_file) -> list:
    ids = list(ad_id_args or [])
    if ad_ids_file:
        with open(ad_ids_file) as handle:
            ids.extend(line.strip() for line in handle if line.strip() and not line.startswith("#"))
    ids = dedupe_ids(ids)
    if not ids:
        raise SystemExit("Pass --ad-id and/or --ad-ids-file")
    return ids


def report_path(runs_dir, kind: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return os.path.join(runs_dir, "reports", f"{kind}-{stamp}.json")


def write_report(path, body) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(body, handle, indent=2)
        handle.write("\n")
