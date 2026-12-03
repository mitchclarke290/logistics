import os
import json
import copy

from meta_safety import (
    Graph,
    account_is_writable,
    compatible_state,
    dedupe_ids,
    is_engagement_audience,
    lifetime_window,
    normalize_act,
    mapping_is_stale,
    ownership_problems,
    plan_path,
    read_ad_ids,
    redact,
    report_path,
    require_distinct_accounts,
    require_plan,
    sanitize_targeting,
    special_ad_categories,
    state_path,
    write_plan,
    write_report,
)

# Token and account ids are injected by apply_job(). Never hardcode either.
def _load_meta_token():
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    if token:
        return token
    env_file = os.path.join(os.path.expanduser("~"), ".openclaw", ".env")
    if os.path.exists(env_file):
        with open(env_file) as handle:
            for line in handle:
                if line.startswith("META_ACCESS_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if token:
                        return token
    raise SystemExit("META_ACCESS_TOKEN is not set (env or ~/.openclaw/.env)")


ACCESS_TOKEN = ""
SOURCE_AD_ACCOUNT = ""
DEST_AD_ACCOUNT = ""
SOURCE_ACCOUNT_NUM = ""
DEST_ACCOUNT_NUM = ""
TARGET_AD_IDS = []
DRY_RUN = True
RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runs")
STATE_FILE = ""
PLAN_FILE = ""
GRAPH = None
SOURCE_ACCOUNT = {}
DEST_ACCOUNT = {}
ACTIVE_PLAN = None

id_map = {
    "campaigns": {},
    "adsets": {},
    "creatives": {},
    "audiences": {},
    "images": {},
    "videos": {},
    "ads": {},
}

required_campaigns = set()
required_adsets = set()
campaign_cache = {}
adset_cache = {}
ad_cache = {}
failures = []
engagement_skipped = []
shared_audiences = []
engagement_ids = set()

IMAGE_HASH_KEYS = {"image_hash", "hash", "thumbnail_hash"}
VIDEO_ID_KEYS = {"video_id"}
TOOL = "meta_migration"


def _reset_run_state():
    for key in id_map:
        id_map[key].clear()
    required_campaigns.clear()
    required_adsets.clear()
    campaign_cache.clear()
    adset_cache.clear()
    ad_cache.clear()
    failures.clear()
    engagement_skipped.clear()
    shared_audiences.clear()
    engagement_ids.clear()


def apply_job(source, dest, ad_ids, dry_run=True):
    """Point this module at one same-platform Meta copy. Dry-run unless dry_run is False."""
    global ACCESS_TOKEN, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT
    global SOURCE_ACCOUNT_NUM, DEST_ACCOUNT_NUM, DRY_RUN
    global STATE_FILE, PLAN_FILE, GRAPH, ACTIVE_PLAN
    source_act = normalize_act(source)
    dest_act = normalize_act(dest)
    require_distinct_accounts(source_act, dest_act)
    ids = dedupe_ids(ad_ids)
    if not ids:
        raise SystemExit("Pass at least one ad id")
    ACTIVE_PLAN = None
    ACCESS_TOKEN = _load_meta_token()
    SOURCE_AD_ACCOUNT = source_act
    DEST_AD_ACCOUNT = dest_act
    SOURCE_ACCOUNT_NUM = source_act.replace("act_", "", 1)
    DEST_ACCOUNT_NUM = dest_act.replace("act_", "", 1)
    DRY_RUN = dry_run
    TARGET_AD_IDS.clear()
    TARGET_AD_IDS.extend(ids)
    os.makedirs(RUNS_DIR, exist_ok=True)
    STATE_FILE = state_path(RUNS_DIR, TOOL, source_act, dest_act)
    PLAN_FILE = plan_path(RUNS_DIR, TOOL, source_act, dest_act, ids)
    GRAPH = Graph(ACCESS_TOKEN, dry_run)
    _reset_run_state()


def api_call(method, endpoint, payload=None, form=None, retries=3, dry_run_result=None):
    return GRAPH.call(
        method,
        endpoint,
        payload=payload,
        form=form,
        retries=retries,
        dry_run_result=dry_run_result,
    )


def batch_get(ids, fields):
    return GRAPH.batch_get(ids, fields)


def load_state():
    if DRY_RUN or not STATE_FILE or not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r") as handle:
            saved = json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Could not read state file ({exc}). Starting fresh.")
        return
    if not compatible_state(saved, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT):
        print(f"Ignoring state file that does not match {SOURCE_AD_ACCOUNT} -> {DEST_AD_ACCOUNT}.")
        return
    for key in id_map:
        id_map[key].update(saved.get("map", {}).get(key, {}))
    print(f"Resumed state from {STATE_FILE}")


def save_state():
    if DRY_RUN or not STATE_FILE:
        return
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        payload = {
            "source": SOURCE_AD_ACCOUNT,
            "dest": DEST_AD_ACCOUNT,
            "ad_ids": list(TARGET_AD_IDS),
            "map": id_map,
        }
        with open(STATE_FILE, "w") as handle:
            json.dump(payload, handle, indent=2)
    except OSError as exc:
        print(f"Warning: could not persist state ({exc}).")


def _note_failure(message):
    safe = redact(message)
    failures.append(safe)
    print(safe)


def preflight():
    """Read both accounts and every target ad before any create."""
    global SOURCE_ACCOUNT, DEST_ACCOUNT
    print("\n--- Preflight ---")
    try:
        SOURCE_ACCOUNT = api_call("GET", f"{SOURCE_AD_ACCOUNT}?fields=id,name,account_status")
        DEST_ACCOUNT = api_call("GET", f"{DEST_AD_ACCOUNT}?fields=id,name,account_status")
    except Exception as exc:
        raise SystemExit(f"Could not read both ad accounts ({redact(exc)}). Nothing was created.")

    print(
        f"Source: {SOURCE_ACCOUNT.get('name')} ({SOURCE_AD_ACCOUNT}) "
        f"status={SOURCE_ACCOUNT.get('account_status')}"
    )
    print(
        f"Dest:   {DEST_ACCOUNT.get('name')} ({DEST_AD_ACCOUNT}) "
        f"status={DEST_ACCOUNT.get('account_status')}"
    )
    if not account_is_writable(DEST_ACCOUNT.get("account_status")):
        raise SystemExit(
            f"Destination {DEST_AD_ACCOUNT} is not writable "
            f"(account_status={DEST_ACCOUNT.get('account_status')}). Nothing was created."
        )

    fields = "id,name,account_id,adset_id,campaign_id,status,creative{id},tracking_specs,conversion_domain"
    try:
        rows = batch_get(TARGET_AD_IDS, fields)
    except Exception as exc:
        raise SystemExit(f"Could not read the target ads ({redact(exc)}). Nothing was created.")

    owned, problems = ownership_problems(rows, TARGET_AD_IDS, SOURCE_AD_ACCOUNT)
    if problems:
        for problem in problems:
            print(f"  {problem}")
        raise SystemExit(
            f"{len(problems)} ad(s) are missing or not in {SOURCE_AD_ACCOUNT}. Nothing was created."
        )
    missing_parents = [
        ad_id for ad_id, row in owned.items()
        if not row.get("adset_id") or not row.get("campaign_id")
    ]
    if missing_parents:
        raise SystemExit(
            "These ads have no campaign or ad set, so they were not copied: "
            + ", ".join(missing_parents)
        )
    ad_cache.update(owned)
    print(f"All {len(owned)} ads belong to {SOURCE_AD_ACCOUNT}.")


def verify_saved_ids():
    """Drop resumed ids that are not actually in the destination account."""
    if DRY_RUN:
        return
    kinds = ("campaigns", "adsets", "ads", "creatives")
    all_ids = []
    for kind in kinds:
        all_ids.extend(id_map[kind].values())
    all_ids = [item for item in all_ids if item and not str(item).startswith("dummy_")]
    if not all_ids:
        return
    try:
        rows = batch_get(all_ids, "id,account_id")
    except Exception as exc:
        print(f"Could not verify resumed ids ({redact(exc)}). They will be reused as stored.")
        return
    stale = []
    for kind in kinds:
        for source_id, dest_id in list(id_map[kind].items()):
            row = rows.get(str(dest_id)) or {}
            if mapping_is_stale(row, DEST_ACCOUNT_NUM):
                stale.append(f"{kind} {source_id}->{dest_id}")
                del id_map[kind][source_id]
    if stale:
        print(f"Dropped {len(stale)} resumed id(s) that are not in {DEST_AD_ACCOUNT}.")
        save_state()


def _extract_image_hash(result, fallback):
    images = result.get("images")
    if isinstance(images, dict):
        for value in images.values():
            if isinstance(value, dict) and value.get("hash"):
                return value["hash"]
    if result.get("hash"):
        return result["hash"]
    return fallback


def migrate_image(old_hash):
    if old_hash in id_map["images"]:
        return id_map["images"][old_hash]

    if DRY_RUN:
        print(f"   [DRY RUN] Would copy image {old_hash} -> {DEST_AD_ACCOUNT}")
        new_hash = old_hash
    else:
        form = {"copy_from": json.dumps({"source_account_id": SOURCE_ACCOUNT_NUM, "hash": old_hash})}
        result = api_call("POST", f"{DEST_AD_ACCOUNT}/adimages", form=form)
        new_hash = _extract_image_hash(result, fallback=old_hash)

    id_map["images"][old_hash] = new_hash
    return new_hash


def migrate_video(old_id):
    if old_id in id_map["videos"]:
        return id_map["videos"][old_id]

    if DRY_RUN:
        print(f"   [DRY RUN] Would copy video {old_id} -> {DEST_AD_ACCOUNT}")
        new_id = GRAPH._dummy_id()
    else:
        info = api_call("GET", f"{old_id}?fields=source,title")
        source_url = info.get("source")
        if not source_url:
            raise RuntimeError(f"Video {old_id} has no downloadable source URL.")
        form = {"file_url": source_url}
        if info.get("title"):
            form["title"] = info["title"]
        result = api_call("POST", f"{DEST_AD_ACCOUNT}/advideos", form=form)
        new_id = result.get("id")

    id_map["videos"][old_id] = new_id
    return new_id


def remap_media(obj):
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if key in IMAGE_HASH_KEYS and isinstance(value, str):
                obj[key] = migrate_image(value)
            elif key in VIDEO_ID_KEYS and isinstance(value, str):
                obj[key] = migrate_video(value)
            else:
                remap_media(value)
    elif isinstance(obj, list):
        for item in obj:
            remap_media(item)


def discover_dependencies():
    print("\n--- Discovering Dependencies ---")
    for ad_id in TARGET_AD_IDS:
        ad_data = ad_cache[ad_id]
        required_adsets.add(ad_data["adset_id"])
        required_campaigns.add(ad_data["campaign_id"])
    print(f"Found {len(required_campaigns)} Campaigns and {len(required_adsets)} Ad Sets to migrate.")


def fetch_adset_details():
    fields = (
        "name,campaign_id,bid_strategy,billing_event,optimization_goal,targeting,"
        "daily_budget,lifetime_budget,bid_amount,promoted_object,start_time,end_time,"
        "destination_type,attribution_spec"
    )
    if not required_adsets:
        return
    try:
        rows = batch_get(sorted(required_adsets), fields)
    except Exception as exc:
        _note_failure(f"Could not fetch ad sets: {exc}")
        return
    for adset_id in required_adsets:
        row = rows.get(adset_id) or {}
        if row.get("error") or not row.get("id"):
            _note_failure(f"Could not fetch Ad Set {adset_id}: {row.get('error') or 'empty response'}")
            continue
        adset_cache[adset_id] = row


def _collect_required_audiences():
    audience_ids = set()
    for adset in adset_cache.values():
        targeting = adset.get("targeting") or {}
        for key in ("custom_audiences", "excluded_custom_audiences"):
            for entry in targeting.get(key, []):
                if entry.get("id"):
                    audience_ids.add(entry["id"])
    return audience_ids


def _share_audience(aud_id, name):
    """Share an existing non-engagement audience. The id stays the same."""
    form = {
        "adaccounts": json.dumps([DEST_ACCOUNT_NUM]),
        "relationship_type": json.dumps(["AGENCY"]),
        "permissions": "targeting",
    }
    api_call("POST", f"{aud_id}/adaccounts", form=form)
    id_map["audiences"][aud_id] = aud_id
    shared_audiences.append({"id": aud_id, "name": name})
    print(f"Shared audience with destination: {name} ({aud_id})")


def handle_audiences():
    """Recreate rule audiences, share other non-engagement audiences, report engagement."""
    print("\n--- Handling Referenced Audiences ---")
    required = _collect_required_audiences()
    if not required:
        print("No custom audiences referenced by the targeted ad sets.")
        return

    try:
        details = batch_get(sorted(required), "id,name,subtype,description,retention_days")
    except Exception as exc:
        _note_failure(f"Could not read audiences: {exc}")
        return

    recreatable = {"WEBSITE", "APP", "OFFLINE_CONVERSION"}
    for aud_id in required:
        if aud_id in id_map["audiences"]:
            continue
        aud = details.get(aud_id) or {}
        if aud.get("error") or not aud.get("id"):
            _note_failure(f"Could not migrate audience {aud_id}: {aud.get('error') or 'empty response'}")
            continue
        subtype = aud.get("subtype")
        name = aud.get("name", aud_id)
        try:
            if is_engagement_audience(aud):
                engagement_ids.add(aud_id)
                engagement_skipped.append({"id": aud_id, "name": name, "subtype": subtype})
                print(f"   Skipping engagement audience (rebuild by hand): {name} ({aud_id})")
                continue

            rule = None
            if subtype in recreatable:
                try:
                    rule = api_call("GET", f"{aud_id}?fields=rule").get("rule")
                except Exception as rule_err:
                    print(f"   Could not read rule for {name} ({redact(rule_err)}); will share instead.")

            if rule:
                payload = {
                    "name": f"[Migrated] {name}",
                    "rule": rule,
                    "prefill": True,
                }
                if aud.get("description"):
                    payload["description"] = aud["description"]
                if aud.get("retention_days"):
                    payload["retention_days"] = aud["retention_days"]
                try:
                    new_aud = api_call("POST", f"{DEST_AD_ACCOUNT}/customaudiences", payload)
                    id_map["audiences"][aud_id] = new_aud["id"]
                    print(f"Recreated rule-based audience: {name} -> {new_aud['id']}")
                except Exception as create_exc:
                    # Dest cannot build the rule when it lacks the pixel. Share the
                    # source audience so the ad set keeps the same targeting.
                    if not any(code in str(create_exc) for code in ("2654", "1713140")):
                        raise
                    print(f"   Recreate blocked by event-source permission ({redact(create_exc)}).")
                    print(f"   Sharing the existing audience instead: {name}")
                    _share_audience(aud_id, name)
            else:
                _share_audience(aud_id, name)
        except Exception as exc:
            _note_failure(f"Could not migrate audience {aud_id}: {exc}")

    save_state()


def clone_campaigns():
    print("\n--- Cloning Required Campaigns ---")
    if not required_campaigns:
        return
    fields = "name,objective,status,special_ad_categories,daily_budget,lifetime_budget,bid_strategy,spend_cap"
    try:
        rows = batch_get(sorted(required_campaigns), fields)
    except Exception as exc:
        _note_failure(f"Could not fetch campaigns: {exc}")
        return

    for camp_id in required_campaigns:
        camp = rows.get(camp_id) or {}
        if camp.get("error") or not camp.get("id"):
            _note_failure(f"Failed to read Campaign {camp_id}: {camp.get('error') or 'empty response'}")
            continue
        campaign_cache[camp_id] = camp
        if camp_id in id_map["campaigns"]:
            print(f"Skipping already-cloned Campaign: {camp_id}")
            continue
        try:
            payload = {
                "name": f"[Migrated] {camp['name']}",
                "objective": camp["objective"],
                "status": "PAUSED",
                "special_ad_categories": special_ad_categories(camp.get("special_ad_categories")),
            }
            campaign_is_cbo = bool(camp.get("daily_budget") or camp.get("lifetime_budget"))
            if camp.get("daily_budget"):
                payload["daily_budget"] = camp["daily_budget"]
            if camp.get("lifetime_budget"):
                payload["lifetime_budget"] = camp["lifetime_budget"]
            if camp.get("bid_strategy"):
                payload["bid_strategy"] = camp["bid_strategy"]
            if camp.get("spend_cap"):
                payload["spend_cap"] = camp["spend_cap"]
            if not campaign_is_cbo:
                payload["is_adset_budget_sharing_enabled"] = False

            new_camp = api_call("POST", f"{DEST_AD_ACCOUNT}/campaigns", payload)
            id_map["campaigns"][camp_id] = new_camp["id"]
            print(f"Mapped Campaign: {camp_id} -> {new_camp['id']}")
            save_state()
        except Exception as exc:
            _note_failure(f"Failed to clone Campaign {camp_id}: {exc}")


def _remap_audiences_in_targeting(targeting):
    """Swap mapped audiences. Engagement is dropped. Anything else unmapped blocks the ad set."""
    missing = []
    for aud_type in ("custom_audiences", "excluded_custom_audiences"):
        if aud_type not in targeting:
            continue
        kept = []
        for entry in targeting[aud_type]:
            old_id = entry.get("id")
            if old_id in id_map["audiences"]:
                entry["id"] = id_map["audiences"][old_id]
                kept.append(entry)
            elif old_id in engagement_ids:
                print(f"   Dropping engagement audience {old_id} from {aud_type}. Rebuild it by hand.")
            else:
                print(f"   Unmapped audience {old_id} in {aud_type}.")
                missing.append(old_id)
        if kept:
            targeting[aud_type] = kept
        else:
            del targeting[aud_type]
    if missing:
        raise RuntimeError(
            "Refusing to create this ad set because audiences could not be mapped: "
            + ", ".join(missing)
            + ". Creating it would widen targeting."
        )


def _apply_lifetime_schedule(adset, payload):
    if not payload.get("lifetime_budget"):
        return
    start, end = lifetime_window(adset.get("start_time"), adset.get("end_time"))
    if start:
        payload["start_time"] = start
    if end:
        payload["end_time"] = end


def clone_adsets():
    print("\n--- Cloning Required Ad Sets ---")
    for adset_id in required_adsets:
        if adset_id in id_map["adsets"]:
            print(f"Skipping already-cloned Ad Set: {adset_id}")
            continue

        adset = adset_cache.get(adset_id)
        if adset is None:
            _note_failure(f"No cached data for Ad Set {adset_id}; skipping.")
            continue

        source_campaign_id = adset["campaign_id"]
        if source_campaign_id not in id_map["campaigns"]:
            _note_failure(f"Parent campaign for Ad Set {adset_id} was not cloned; skipping.")
            continue

        try:
            targeting = sanitize_targeting(copy.deepcopy(adset.get("targeting") or {}))
            _remap_audiences_in_targeting(targeting)

            payload = {
                "name": f"[Migrated] {adset['name']}",
                "campaign_id": id_map["campaigns"][source_campaign_id],
                "status": "PAUSED",
                "targeting": targeting,
            }
            for field in (
                "bid_strategy", "billing_event", "optimization_goal", "bid_amount",
                "promoted_object", "destination_type", "attribution_spec",
            ):
                if adset.get(field) is not None:
                    payload[field] = adset[field]

            parent = campaign_cache.get(source_campaign_id, {})
            campaign_is_cbo = bool(parent.get("daily_budget") or parent.get("lifetime_budget"))
            if not campaign_is_cbo:
                if adset.get("daily_budget"):
                    payload["daily_budget"] = adset["daily_budget"]
                if adset.get("lifetime_budget"):
                    payload["lifetime_budget"] = adset["lifetime_budget"]

            _apply_lifetime_schedule(adset, payload)

            new_adset = api_call("POST", f"{DEST_AD_ACCOUNT}/adsets", payload)
            id_map["adsets"][adset_id] = new_adset["id"]
            print(f"Mapped Ad Set: {adset_id} -> {new_adset['id']}")
            save_state()
        except Exception as exc:
            _note_failure(f"Failed to clone Ad Set {adset_id}: {exc}")


def _fetch_creative_for_ad(ad_id, creative_stub):
    creative_fields = (
        "id,name,object_story_spec,asset_feed_spec,object_story_id,effective_object_story_id,"
        "image_hash,video_id,thumbnail_url,image_url,object_type,url_tags"
    )
    source_creative_id = (creative_stub or {}).get("id")

    try:
        ad = api_call("GET", f"{ad_id}?fields=creative{{{creative_fields}}}")
        creative = ad.get("creative") or {}
        if (
            creative.get("object_story_spec")
            or creative.get("asset_feed_spec")
            or creative.get("object_story_id")
            or creative.get("effective_object_story_id")
        ):
            return creative
    except Exception as exc:
        print(f"   Could not expand creative via ad {ad_id}: {redact(exc)}")

    if not source_creative_id:
        raise RuntimeError(f"Ad {ad_id} has no creative id to fall back on.")

    try:
        batch = batch_get([source_creative_id], creative_fields)
        creative = batch.get(source_creative_id) or {}
        if creative and not creative.get("error"):
            return creative
    except Exception as exc:
        print(f"   Could not batch-load creative {source_creative_id}: {redact(exc)}")

    return api_call("GET", f"{source_creative_id}?fields={creative_fields}")


def sanitize_and_clone_creative(ad_id, creative_stub):
    source_creative_id = (creative_stub or {}).get("id")
    if source_creative_id and source_creative_id in id_map["creatives"]:
        return id_map["creatives"][source_creative_id]

    old_creative = _fetch_creative_for_ad(ad_id, creative_stub)
    source_creative_id = old_creative.get("id") or source_creative_id or f"ad_{ad_id}"

    if source_creative_id in id_map["creatives"]:
        return id_map["creatives"][source_creative_id]

    name = f"[Migrated] {old_creative.get('name', 'Creative')}"
    story_id = old_creative.get("object_story_id") or old_creative.get("effective_object_story_id")
    if story_id:
        try:
            new_creative = api_call(
                "POST",
                f"{DEST_AD_ACCOUNT}/adcreatives",
                {"name": name, "object_story_id": story_id},
            )
            id_map["creatives"][source_creative_id] = new_creative["id"]
            save_state()
            print(f"   Creative via object_story_id: {story_id} -> {new_creative['id']}")
            return new_creative["id"]
        except Exception as exc:
            print(f"   Page post reuse failed ({redact(exc)}); rebuilding the creative.")

    payload = {"name": name}

    if "asset_feed_spec" in old_creative:
        spec = old_creative["asset_feed_spec"]
        remap_media(spec)
        payload["asset_feed_spec"] = spec
    elif "object_story_spec" in old_creative:
        spec = old_creative["object_story_spec"]
        remap_media(spec)
        payload["object_story_spec"] = spec
    elif "object_story_id" in old_creative:
        payload["object_story_id"] = old_creative["object_story_id"]
    else:
        raise RuntimeError(
            f"Creative {source_creative_id} has no object_story_spec, "
            f"asset_feed_spec, or object_story_id to clone."
        )

    try:
        new_creative = api_call("POST", f"{DEST_AD_ACCOUNT}/adcreatives", payload)
    except Exception as primary_err:
        if "object_story_id" in payload and old_creative.get("object_story_spec"):
            print(f"   object_story_id create failed ({redact(primary_err)}); retrying with object_story_spec...")
            spec = old_creative["object_story_spec"]
            remap_media(spec)
            payload = {
                "name": f"[Migrated] {old_creative.get('name', 'Creative')}",
                "object_story_spec": spec,
            }
            new_creative = api_call("POST", f"{DEST_AD_ACCOUNT}/adcreatives", payload)
        else:
            raise

    id_map["creatives"][source_creative_id] = new_creative["id"]
    save_state()
    return new_creative["id"]


def clone_ads():
    print("\n--- Cloning Target Ads ---")
    for ad_id in TARGET_AD_IDS:
        if ad_id in id_map["ads"]:
            print(f"Skipping already-cloned Ad: {ad_id}")
            continue
        try:
            ad = ad_cache[ad_id]
            old_adset_id = ad["adset_id"]
            if old_adset_id not in id_map["adsets"]:
                _note_failure(f"Parent ad set for Ad {ad_id} was not cloned; skipping.")
                continue

            new_creative_id = sanitize_and_clone_creative(ad_id, ad.get("creative"))
            payload = {
                "name": ad["name"],
                "adset_id": id_map["adsets"][old_adset_id],
                "creative": {"creative_id": new_creative_id},
                "status": "PAUSED",
            }
            if ad.get("tracking_specs"):
                payload["tracking_specs"] = ad["tracking_specs"]
            if ad.get("conversion_domain"):
                payload["conversion_domain"] = ad["conversion_domain"]

            try:
                new_ad = api_call("POST", f"{DEST_AD_ACCOUNT}/ads", payload)
            except Exception as exc:
                err = str(exc)
                if ad.get("tracking_specs") and "tracking" in err.lower():
                    print(f"   Retrying ad {ad_id} without tracking_specs ({redact(exc)})")
                    payload.pop("tracking_specs", None)
                    new_ad = api_call("POST", f"{DEST_AD_ACCOUNT}/ads", payload)
                else:
                    raise

            id_map["ads"][ad_id] = new_ad.get("id", GRAPH._dummy_id())
            print(f"Mapped Ad: {ad_id} -> {id_map['ads'][ad_id]}")
            save_state()
        except Exception as exc:
            _note_failure(f"Failed to migrate Ad {ad_id}: {exc}")


def _unique_engagement():
    seen = set()
    rows = []
    for row in engagement_skipped:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        rows.append(row)
    return rows


def finish():
    created = [ad_id for ad_id in TARGET_AD_IDS if ad_id in id_map["ads"]]
    missed = [ad_id for ad_id in TARGET_AD_IDS if ad_id not in id_map["ads"]]
    for ad_id in missed:
        message = f"Ad {ad_id} was not copied."
        if message not in failures and not any(ad_id in item for item in failures):
            failures.append(message)

    report = {
        "dry_run": DRY_RUN,
        "source": SOURCE_AD_ACCOUNT,
        "dest": DEST_AD_ACCOUNT,
        "source_name": SOURCE_ACCOUNT.get("name"),
        "dest_name": DEST_ACCOUNT.get("name"),
        "copied": created,
        "failed_messages": failures,
        "engagement_audiences_skipped": _unique_engagement(),
        "audiences_shared": shared_audiences,
        "counts": {
            "target_ads": len(TARGET_AD_IDS),
            "copied": len(created),
            "failed": len(failures),
            "engagement_audiences_skipped": len(_unique_engagement()),
        },
    }
    path = report_path(RUNS_DIR, TOOL)
    write_report(path, report)

    print("\n========== SUMMARY ==========")
    print(f"Copied / would copy: {len(created)}")
    print(f"Failed: {len(failures)}")
    for item in failures:
        print(f"  - {item}")
    engagement = _unique_engagement()
    print("\n========== ENGAGEMENT AUDIENCES (skipped — recreate manually) ==========")
    if not engagement:
        print("None encountered during this run.")
    else:
        for row in engagement:
            print(f"  - {row['name']} | subtype={row.get('subtype')} | id={row['id']}")
    print(f"\nReport: {path}")

    if DRY_RUN:
        write_plan(
            PLAN_FILE,
            TOOL,
            SOURCE_AD_ACCOUNT,
            DEST_AD_ACCOUNT,
            TARGET_AD_IDS,
            SOURCE_ACCOUNT.get("name"),
            DEST_ACCOUNT.get("name"),
            gaps=list(TARGET_AD_IDS),
        )
        print("Dry-run plan saved. --confirm is allowed for this exact ad list.")
        print("The plan expires in 24 hours.")
        print(f"Plan: {PLAN_FILE}")

    return report


def run():
    print(f"Initializing Targeted Migration... (DRY_RUN mode is {DRY_RUN})\n")
    print(f"Source {SOURCE_AD_ACCOUNT} -> dest {DEST_AD_ACCOUNT} ads={len(TARGET_AD_IDS)}")
    preflight()
    if not DRY_RUN:
        global ACTIVE_PLAN
        ACTIVE_PLAN = require_plan(PLAN_FILE, TOOL, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT, TARGET_AD_IDS)
    load_state()
    verify_saved_ids()
    discover_dependencies()
    fetch_adset_details()
    handle_audiences()
    clone_campaigns()
    clone_adsets()
    clone_ads()
    print("\nTargeted Migration pipeline complete.")
    report = finish()
    if failures:
        raise SystemExit(1)
    return report


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Copy Meta ads from one ad account to another. Dry-run unless --confirm."
    )
    parser.add_argument("--source", required=True, help="Source ad account, act_ id or digits")
    parser.add_argument("--dest", required=True, help="Destination ad account, same platform")
    parser.add_argument("--ad-id", action="append", default=[], help="Repeat for each source ad id")
    parser.add_argument("--ad-ids-file", help="Text file of source ad ids, one per line")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Create paused copies. Requires a dry run of this exact list in the last 24 hours.",
    )
    args = parser.parse_args()
    try:
        ids = read_ad_ids(args.ad_id, args.ad_ids_file)
        apply_job(args.source, args.dest, ids, dry_run=not args.confirm)
        run()
    except SystemExit:
        raise
    except Exception as exc:
        sys.exit(redact(exc))
