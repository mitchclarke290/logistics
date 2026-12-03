"""
Reconcile source TARGET ads against the destination account.

- Matches by campaign / ad set / ad name (ignores a "[Migrated] " prefix).
- Skips anything already present (e.g. CSV import with creatives attached).
- Creates only missing campaigns, ad sets, and ads.
- Prefers reusing effective_object_story_id, then an exact ad name. No fuzzy name match.
- Refuses to guess when two destination objects share a name.
- Does NOT migrate engagement audiences; lists them at the end for manual setup.
"""

import json
import os
import copy
from collections import defaultdict

import meta_migration as migration
from meta_safety import (
    account_is_writable,
    compatible_state,
    creative_name_fallbacks,
    is_engagement_audience,
    lifetime_window,
    mapping_is_stale,
    norm_name,
    ownership_problems,
    pick_unique,
    plan_path,
    read_ad_ids,
    redact,
    report_path,
    require_plan,
    sanitize_targeting,
    special_ad_categories,
    state_path,
    unexpected_gaps,
    write_plan,
    write_report,
)

SOURCE_ACCOUNT_NUM = ""
DEST_ACCOUNT_NUM = ""

# Set from the migration job. Confirm is the only path that creates.
DRY_RUN = True

RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'runs')
STATE_FILE = ""
PLAN_FILE = ""
ACTIVE_PLAN = None
TOOL = "reconcile"

SOURCE_AD_ACCOUNT = ""
DEST_AD_ACCOUNT = ""
TARGET_AD_IDS = []

IMAGE_HASH_KEYS = {'image_hash', 'hash', 'thumbnail_hash'}

state = {
    'campaigns': {},   # source_id -> dest_id
    'adsets': {},
    'creatives': {},
    'audiences': {},   # source_id -> dest_id (non-engagement only)
    'images': {},
    'ads': {},
}

# name-normalized lookups built from the live destination account
dest_campaigns_by_name = {}   # normalized name -> {id, name, raw, daily_budget, lifetime_budget}
dest_adsets_by_key = {}       # (camp_name, adset_name) -> {id, name, campaign_id}
dest_ads_by_key = {}          # (camp_name, adset_name, ad_name) -> {id, name, ...}
dest_creative_by_ad_name = {}  # normalized ad name -> creative_id (from CSV imports)
dest_creative_by_story = {}    # effective_object_story_id -> creative_id
dest_campaign_budget = {}      # dest campaign id -> bool is_cbo

engagement_audiences_skipped = []  # list of dicts for final report
manual_actions = []  # ToS / account setup steps the user must do
targeting_gaps = []  # audiences dropped from an ad set that was still created
dest_ambiguous = []  # name collisions we refused to guess
source_ads = {}
source_adsets = {}
source_campaigns = {}


# ==========================================
# HELPERS
# ==========================================
def load_state():
    if not STATE_FILE or not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE) as handle:
            saved = json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Could not read state file ({exc}). Starting fresh.")
        return
    if not compatible_state(saved, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT):
        print(f"Ignoring state file that does not match {SOURCE_AD_ACCOUNT} -> {DEST_AD_ACCOUNT}.")
        return
    saved_map = saved.get("map") or {}
    for key in state:
        state[key].update(saved_map.get(key, {}))
    print(f"Loaded reconcile state from {STATE_FILE}")


def save_state():
    if DRY_RUN or not STATE_FILE:
        return
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    payload = {
        "source": SOURCE_AD_ACCOUNT,
        "dest": DEST_AD_ACCOUNT,
        "ad_ids": list(TARGET_AD_IDS),
        "map": state,
    }
    with open(STATE_FILE, "w") as handle:
        json.dump(payload, handle, indent=2)


def api_call(method, endpoint, payload=None, form=None, retries=3, dry_run_result=None):
    return migration.GRAPH.call(
        method,
        endpoint,
        payload=payload,
        form=form,
        retries=retries,
        dry_run_result=dry_run_result,
    )


def paged_get(endpoint, params=None):
    return migration.GRAPH.paged_get(endpoint, params)


# ==========================================
# DESTINATION INVENTORY
# ==========================================
def inventory_destination():
    print("\n--- Inventorying Destination Account ---")
    dest_ambiguous.clear()
    camps = paged_get(
        f"{DEST_AD_ACCOUNT}/campaigns",
        {'fields': 'id,name,status,daily_budget,lifetime_budget'},
    )
    adsets = paged_get(
        f"{DEST_AD_ACCOUNT}/adsets",
        {'fields': 'id,name,campaign_id,status'},
    )
    ads = paged_get(
        f"{DEST_AD_ACCOUNT}/ads",
        {'fields': 'id,name,adset_id,status,creative{id,effective_object_story_id,name}'},
    )

    camp_by_id = {c['id']: c for c in camps}
    adset_by_id = {a['id']: a for a in adsets}

    def resolve_bucket(buckets):
        chosen = {}
        for key, matches in buckets.items():
            winner, ambiguous = pick_unique(matches)
            if ambiguous:
                dest_ambiguous.append({
                    "key": list(key) if isinstance(key, tuple) else [key],
                    "ids": [row.get("id") for row in ambiguous],
                    "names": [row.get("name") for row in ambiguous],
                })
                print(f"   Ambiguous destination name {key!r}: {[row.get('id') for row in ambiguous]}")
                continue
            if winner:
                chosen[key] = winner
        return chosen

    campaign_buckets = defaultdict(list)
    dest_campaign_budget.clear()
    for camp in camps:
        campaign_buckets[norm_name(camp.get("name"))].append(camp)
        dest_campaign_budget[camp["id"]] = bool(camp.get("daily_budget") or camp.get("lifetime_budget"))
    dest_campaigns_by_name.clear()
    dest_campaigns_by_name.update(resolve_bucket(campaign_buckets))

    adset_buckets = defaultdict(list)
    for adset in adsets:
        camp = camp_by_id.get(adset["campaign_id"], {})
        key = (norm_name(camp.get("name")), norm_name(adset.get("name")))
        adset_buckets[key].append({**adset, "campaign_name": camp.get("name", "")})
    dest_adsets_by_key.clear()
    dest_adsets_by_key.update(resolve_bucket(adset_buckets))

    ad_buckets = defaultdict(list)
    dest_ads_by_key.clear()
    dest_creative_by_ad_name.clear()
    dest_creative_by_story.clear()
    creative_from_migrated = {}
    for ad in ads:
        aset = adset_by_id.get(ad["adset_id"], {})
        camp = camp_by_id.get(aset.get("campaign_id"), {})
        key = (norm_name(camp.get("name")), norm_name(aset.get("name")), norm_name(ad.get("name")))
        creative = ad.get("creative") or {}
        ad_buckets[key].append({
            **ad,
            "campaign_name": camp.get("name", ""),
            "adset_name": aset.get("name", ""),
            "has_creative": bool(creative.get("id")),
            "creative_id": creative.get("id"),
        })
        if creative.get("id"):
            ad_name_key = norm_name(ad.get("name"))
            migrated = (ad.get("name") or "").startswith("[Migrated] ")
            current = dest_creative_by_ad_name.get(ad_name_key)
            if current is None or (creative_from_migrated.get(ad_name_key) and not migrated):
                dest_creative_by_ad_name[ad_name_key] = creative["id"]
                creative_from_migrated[ad_name_key] = migrated
            story = creative.get("effective_object_story_id")
            if story and story not in dest_creative_by_story:
                dest_creative_by_story[story] = creative["id"]
    dest_ads_by_key.update(resolve_bucket(ad_buckets))

    print(
        f"Destination: {len(camps)} campaigns, {len(adsets)} ad sets, {len(ads)} ads, "
        f"{len(dest_creative_by_ad_name)} reusable creatives by ad name, "
        f"{len(dest_creative_by_story)} by story id"
    )


# ==========================================
# AUDIENCES (non-engagement only)
# ==========================================
def migrate_audience_if_needed(aud_id):
    """Recreate a non-engagement audience. Engagement ones are recorded and skipped."""
    if aud_id in state['audiences']:
        return state['audiences'][aud_id]

    aud = api_call('GET', f'{aud_id}?fields=id,name,subtype,description,retention_days')
    name = aud.get('name', aud_id)
    subtype = aud.get('subtype')

    if is_engagement_audience(aud):
        engagement_audiences_skipped.append({
            'id': aud_id,
            'name': name,
            'subtype': subtype,
        })
        print(f"   Skipping engagement audience: {name} ({aud_id})")
        return None

    recreatable = {'WEBSITE', 'APP', 'OFFLINE_CONVERSION'}
    rule = None
    if subtype in recreatable:
        try:
            rule = api_call('GET', f'{aud_id}?fields=rule').get('rule')
        except Exception as e:
            print(f"   Could not read rule for {name}: {e}")

    if rule:
        payload = {
            'name': f"[Migrated] {name}",
            'rule': rule,
            'prefill': True,
        }
        if aud.get('description'):
            payload['description'] = aud['description']
        if aud.get('retention_days'):
            payload['retention_days'] = aud['retention_days']
        try:
            new_aud = api_call('POST', f'{DEST_AD_ACCOUNT}/customaudiences', payload)
        except Exception as e:
            err = str(e)
            if '2663' in err or 'Terms of service' in err:
                note = (
                    'Accept Custom Audience TOS for dest account: '
                    f'https://www.facebook.com/customaudiences/app/tos/?act={DEST_ACCOUNT_NUM}'
                )
                if note not in manual_actions:
                    manual_actions.append(note)
                print(f"   Audience recreate blocked by TOS ({name}); continuing without it.")
                return None
            print(f"   Audience recreate failed for {name}: {e}")
            return None
        state['audiences'][aud_id] = new_aud['id']
        print(f"   Recreated audience: {name} -> {new_aud['id']}")
    else:
        print(f"   Leaving audience unmapped (manual if needed): {name} ({subtype})")
        return None

    save_state()
    return state['audiences'][aud_id]


def remap_targeting(targeting):
    """Swap non-engagement audiences; drop engagement + anything we couldn't map."""
    targeting = sanitize_targeting(copy.deepcopy(targeting or {}))
    for aud_type in ('custom_audiences', 'excluded_custom_audiences'):
        if aud_type not in targeting:
            continue
        kept = []
        for entry in targeting[aud_type]:
            old_id = entry.get('id')
            if not old_id:
                continue
            new_id = migrate_audience_if_needed(old_id)
            if new_id:
                entry = dict(entry)
                entry['id'] = new_id
                kept.append(entry)
            else:
                engagement_hit = any(row["id"] == old_id for row in engagement_audiences_skipped)
                if not engagement_hit:
                    targeting_gaps.append({
                        "audience_id": old_id,
                        "placement": aud_type,
                    })
                    print(f"   Targeting gap: dropped unmapped audience {old_id} from {aud_type}.")
        if kept:
            targeting[aud_type] = kept
        else:
            del targeting[aud_type]
    return targeting


# ==========================================
# ENSURE PARENTS + CREATE MISSING ADS
# ==========================================
def ensure_campaign(source_campaign_id):
    if source_campaign_id in state['campaigns']:
        return state['campaigns'][source_campaign_id]

    camp = source_campaigns.get(source_campaign_id)
    if not camp:
        fields = 'name,objective,status,special_ad_categories,daily_budget,lifetime_budget,bid_strategy,spend_cap'
        camp = api_call('GET', f"{source_campaign_id}?fields={fields}")
        source_campaigns[source_campaign_id] = camp
    key = norm_name(camp['name'])
    if _key_is_ambiguous(key):
        raise RuntimeError(f"Ambiguous destination campaigns named {key!r}. Refusing to guess.")

    existing = dest_campaigns_by_name.get(key)
    if existing:
        state['campaigns'][source_campaign_id] = existing['id']
        print(f"   Campaign already in dest: {key} -> {existing['id']}")
        save_state()
        return existing['id']

    payload = {
        'name': f"[Migrated] {camp['name']}",
        'objective': camp['objective'],
        'status': 'PAUSED',
        'special_ad_categories': special_ad_categories(camp.get('special_ad_categories')),
    }
    campaign_is_cbo = bool(camp.get('daily_budget') or camp.get('lifetime_budget'))
    if camp.get('daily_budget'):
        payload['daily_budget'] = camp['daily_budget']
    if camp.get('lifetime_budget'):
        payload['lifetime_budget'] = camp['lifetime_budget']
    if camp.get('bid_strategy'):
        payload['bid_strategy'] = camp['bid_strategy']
    if camp.get('spend_cap'):
        payload['spend_cap'] = camp['spend_cap']
    if not campaign_is_cbo:
        payload['is_adset_budget_sharing_enabled'] = False

    new_camp = api_call('POST', f'{DEST_AD_ACCOUNT}/campaigns', payload)
    state['campaigns'][source_campaign_id] = new_camp['id']
    dest_campaigns_by_name[key] = {'id': new_camp['id'], 'name': payload['name']}
    print(f"   Created campaign: {key} -> {new_camp['id']}")
    save_state()
    return new_camp['id']


def ensure_adset(source_adset_id, source_campaign_id):
    if source_adset_id in state['adsets']:
        return state['adsets'][source_adset_id]

    adset = source_adsets.get(source_adset_id)
    if not adset:
        fields = (
            'name,campaign_id,bid_strategy,billing_event,optimization_goal,targeting,'
            'daily_budget,lifetime_budget,bid_amount,promoted_object,start_time,end_time,'
            'destination_type,attribution_spec'
        )
        adset = api_call('GET', f"{source_adset_id}?fields={fields}")
        source_adsets[source_adset_id] = adset
    camp = source_campaigns.get(source_campaign_id)
    if not camp:
        camp = api_call(
            'GET',
            f"{source_campaign_id}?fields=name,daily_budget,lifetime_budget,objective,special_ad_categories,bid_strategy,spend_cap",
        )
        source_campaigns[source_campaign_id] = camp
    key = (norm_name(camp['name']), norm_name(adset['name']))
    if _key_is_ambiguous(key):
        raise RuntimeError(f"Ambiguous destination ad sets named {key!r}. Refusing to guess.")

    existing = dest_adsets_by_key.get(key)
    if existing:
        state['adsets'][source_adset_id] = existing['id']
        print(f"   Ad set already in dest: {key[1]} -> {existing['id']}")
        save_state()
        return existing['id']

    dest_campaign_id = ensure_campaign(source_campaign_id)
    targeting = remap_targeting(adset.get('targeting', {}))

    payload = {
        'name': f"[Migrated] {adset['name']}",
        'campaign_id': dest_campaign_id,
        'status': 'PAUSED',
        'targeting': targeting,
    }
    for field in (
        'bid_strategy', 'billing_event', 'optimization_goal', 'bid_amount',
        'promoted_object', 'destination_type', 'attribution_spec',
    ):
        if adset.get(field) is not None:
            payload[field] = adset[field]

    # Use DESTINATION campaign budget status — CSV imports may be CBO even when
    # the source campaign used ad-set budgets (or vice versa).
    if dest_campaign_id not in dest_campaign_budget:
        dest_camp = api_call(
            'GET',
            f"{dest_campaign_id}?fields=daily_budget,lifetime_budget",
        )
        dest_campaign_budget[dest_campaign_id] = bool(
            dest_camp.get('daily_budget') or dest_camp.get('lifetime_budget')
        )
    campaign_is_cbo = dest_campaign_budget[dest_campaign_id]

    if not campaign_is_cbo:
        if adset.get('daily_budget'):
            payload['daily_budget'] = adset['daily_budget']
        if adset.get('lifetime_budget'):
            payload['lifetime_budget'] = adset['lifetime_budget']
    else:
        # Under CBO, bid_strategy often lives on the campaign — drop ad-set bid_strategy
        # if Meta rejects it; keep optimization fields.
        print(f"   Dest campaign is CBO; omitting ad-set budget for {key[1]!r}")

    if payload.get('lifetime_budget'):
        start, end = lifetime_window(adset.get('start_time'), adset.get('end_time'))
        if start:
            payload['start_time'] = start
        if end:
            payload['end_time'] = end

    new_adset = api_call('POST', f'{DEST_AD_ACCOUNT}/adsets', payload)
    state['adsets'][source_adset_id] = new_adset['id']
    dest_adsets_by_key[key] = {
        'id': new_adset['id'],
        'name': payload['name'],
        'campaign_id': dest_campaign_id,
    }
    print(f"   Created ad set: {key[1]} -> {new_adset['id']}")
    save_state()
    return new_adset['id']


def migrate_image(old_hash):
    if old_hash in state['images']:
        return state['images'][old_hash]
    form = {'copy_from': json.dumps({'source_account_id': SOURCE_ACCOUNT_NUM, 'hash': old_hash})}
    result = api_call('POST', f'{DEST_AD_ACCOUNT}/adimages', form=form)
    images = result.get('images') or {}
    new_hash = old_hash
    if isinstance(images, dict):
        for v in images.values():
            if isinstance(v, dict) and v.get('hash'):
                new_hash = v['hash']
                break
    elif result.get('hash'):
        new_hash = result['hash']
    state['images'][old_hash] = new_hash
    save_state()
    return new_hash


def remap_images_only(obj):
    """Remap image hashes; leave video_ids alone (expect user-uploaded dest videos / story reuse)."""
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if k in IMAGE_HASH_KEYS and isinstance(v, str):
                try:
                    obj[k] = migrate_image(v)
                except Exception as e:
                    print(f"   Image remap skipped for {v}: {e}")
            else:
                remap_images_only(v)
    elif isinstance(obj, list):
        for item in obj:
            remap_images_only(item)


def _key_is_ambiguous(key):
    wanted = list(key) if isinstance(key, tuple) else [key]
    return any(row.get("key") == wanted for row in dest_ambiguous)


def find_reusable_dest_creative(ad_name, story_id=None):
    if story_id and story_id in dest_creative_by_story:
        return dest_creative_by_story[story_id], 'story_id'

    for candidate in creative_name_fallbacks(ad_name):
        if candidate in dest_creative_by_ad_name:
            return dest_creative_by_ad_name[candidate], f'ad_name:{candidate}'
    return None, None


def create_creative_for_ad(source_ad_id, source_ad_name=None):
    """
    Resolve a destination creative_id for this source ad.

    Order:
      1) Already mapped in state
      2) Reuse dest creative by story id / ad name (including fuzzy CSV matches)
      3) Create via object_story_id
      4) Rebuild from asset_feed_spec / object_story_spec
    """
    if source_ad_id in state['creatives']:
        return state['creatives'][source_ad_id]

    fields = (
        'name,creative{id,name,effective_object_story_id,object_story_id,'
        'object_story_spec,asset_feed_spec,product_set_id}'
    )
    ad = api_call('GET', f"{source_ad_id}?fields={fields}")
    creative = ad.get('creative') or {}
    source_creative_id = creative.get('id') or f'ad_{source_ad_id}'
    ad_name = source_ad_name or ad.get('name') or ''

    if source_creative_id in state['creatives']:
        return state['creatives'][source_creative_id]

    story_id = creative.get('effective_object_story_id') or creative.get('object_story_id')

    reused, how = find_reusable_dest_creative(ad_name, story_id)
    if reused:
        state['creatives'][source_creative_id] = reused
        state['creatives'][source_ad_id] = reused
        save_state()
        print(f"   Reusing dest creative ({how}): {reused}")
        return reused

    name = f"[Migrated] {creative.get('name') or ad_name or 'Creative'}"
    name_key = norm_name(ad_name)

    # Create by referencing the existing Page post.
    if story_id:
        try:
            payload = {'name': name, 'object_story_id': story_id}
            if creative.get('product_set_id'):
                payload['product_set_id'] = creative['product_set_id']
            new_creative = api_call('POST', f'{DEST_AD_ACCOUNT}/adcreatives', payload)
            state['creatives'][source_creative_id] = new_creative['id']
            state['creatives'][source_ad_id] = new_creative['id']
            dest_creative_by_story[story_id] = new_creative['id']
            if name_key:
                dest_creative_by_ad_name[name_key] = new_creative['id']
            save_state()
            print(f"   Creative via object_story_id: {story_id} -> {new_creative['id']}")
            return new_creative['id']
        except Exception as e:
            print(f"   object_story_id create failed ({e}); trying specs...")

    # Rebuild from specs (images remapped; strip adlabels that break cross-account creates).
    payload = {'name': name}
    if creative.get('asset_feed_spec'):
        spec = copy.deepcopy(creative['asset_feed_spec'])
        remap_images_only(spec)

        def strip_adlabels(obj):
            if isinstance(obj, dict):
                obj.pop('adlabels', None)
                for v in obj.values():
                    strip_adlabels(v)
            elif isinstance(obj, list):
                for item in obj:
                    strip_adlabels(item)

        strip_adlabels(spec)
        # AUTOMATIC_FORMAT + PLACEMENT often needs a product set; prefer SINGLE_VIDEO if videos exist.
        if spec.get('optimization_type') == 'PLACEMENT' and not creative.get('product_set_id'):
            if spec.get('videos'):
                spec['ad_formats'] = ['SINGLE_VIDEO']
            elif spec.get('images'):
                spec['ad_formats'] = ['SINGLE_IMAGE']
            spec.pop('optimization_type', None)
        payload['asset_feed_spec'] = spec
        if creative.get('object_story_spec'):
            oss = copy.deepcopy(creative['object_story_spec'])
            payload['object_story_spec'] = {
                k: oss[k] for k in ('page_id', 'instagram_user_id', 'instagram_actor_id')
                if k in oss
            }
    elif creative.get('object_story_spec'):
        spec = copy.deepcopy(creative['object_story_spec'])
        remap_images_only(spec)
        payload['object_story_spec'] = spec
    else:
        raise RuntimeError(
            f"No reusable dest creative and no usable spec for ad {source_ad_id} "
            f"(name={ad_name!r}, story={story_id})"
        )

    new_creative = api_call('POST', f'{DEST_AD_ACCOUNT}/adcreatives', payload)
    state['creatives'][source_creative_id] = new_creative['id']
    state['creatives'][source_ad_id] = new_creative['id']
    if name_key:
        dest_creative_by_ad_name[name_key] = new_creative['id']
    save_state()
    print(f"   Creative via spec rebuild -> {new_creative['id']}")
    return new_creative['id']


def create_ad_with_tos_guard(payload, source_ad_id):
    """Create an ad; surface Lead Gen TOS as a manual action instead of a hard mystery error."""
    try:
        return api_call('POST', f'{DEST_AD_ACCOUNT}/ads', payload)
    except Exception as e:
        err = str(e)
        if '1815089' in err or '1892181' in err or 'Lead Generation Terms' in err:
            note = (
                "Accept Lead Generation Terms of Service on the Facebook Page used by these ads "
                "(Business Settings → Pages → Lead Access / Lead Gen TOS), then re-run."
            )
            if note not in manual_actions:
                manual_actions.append(note)
        raise


def load_source_objects():
    """Read both accounts and every parent the target ads need. No creates."""
    print("\n--- Preflight ---")
    try:
        source_account = api_call("GET", f"{SOURCE_AD_ACCOUNT}?fields=id,name,account_status")
        dest_account = api_call("GET", f"{DEST_AD_ACCOUNT}?fields=id,name,account_status")
    except Exception as exc:
        raise SystemExit(f"Could not read both ad accounts ({redact(exc)}). Nothing was created.")
    print(
        f"Source: {source_account.get('name')} ({SOURCE_AD_ACCOUNT}) "
        f"status={source_account.get('account_status')}"
    )
    print(
        f"Dest:   {dest_account.get('name')} ({DEST_AD_ACCOUNT}) "
        f"status={dest_account.get('account_status')}"
    )
    if not account_is_writable(dest_account.get("account_status")):
        raise SystemExit(
            f"Destination {DEST_AD_ACCOUNT} is not writable "
            f"(account_status={dest_account.get('account_status')}). Nothing was created."
        )

    ad_fields = "id,name,account_id,adset_id,campaign_id,status,tracking_specs,conversion_domain"
    try:
        rows = migration.GRAPH.batch_get(TARGET_AD_IDS, ad_fields)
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

    adset_ids = sorted({row["adset_id"] for row in owned.values()})
    campaign_ids = sorted({row["campaign_id"] for row in owned.values()})
    adset_fields = (
        "id,name,campaign_id,bid_strategy,billing_event,optimization_goal,targeting,"
        "daily_budget,lifetime_budget,bid_amount,promoted_object,start_time,end_time,"
        "destination_type,attribution_spec"
    )
    campaign_fields = (
        "id,name,objective,status,special_ad_categories,daily_budget,lifetime_budget,bid_strategy,spend_cap"
    )
    adset_rows = migration.GRAPH.batch_get(adset_ids, adset_fields)
    campaign_rows = migration.GRAPH.batch_get(campaign_ids, campaign_fields)
    source_ads.clear()
    source_ads.update(owned)
    source_adsets.clear()
    source_campaigns.clear()
    for adset_id in adset_ids:
        row = adset_rows.get(adset_id) or {}
        if row.get("error") or not row.get("id"):
            raise SystemExit(f"Could not read ad set {adset_id}. Nothing was created.")
        source_adsets[adset_id] = row
    for campaign_id in campaign_ids:
        row = campaign_rows.get(campaign_id) or {}
        if row.get("error") or not row.get("id"):
            raise SystemExit(f"Could not read campaign {campaign_id}. Nothing was created.")
        source_campaigns[campaign_id] = row
    print(f"All {len(owned)} ads belong to {SOURCE_AD_ACCOUNT}.")
    return source_account, dest_account


def verify_saved_ids():
    if DRY_RUN:
        return
    kinds = ("campaigns", "adsets", "ads", "creatives")
    all_ids = []
    for kind in kinds:
        all_ids.extend(state[kind].values())
    all_ids = [item for item in all_ids if item and not str(item).startswith("dummy_")]
    if not all_ids:
        return
    try:
        rows = migration.GRAPH.batch_get(all_ids, "id,account_id")
    except Exception as exc:
        print(f"Could not verify resumed ids ({redact(exc)}). They will be reused as stored.")
        return
    stale = []
    for kind in kinds:
        for source_id, dest_id in list(state[kind].items()):
            row = rows.get(str(dest_id)) or {}
            if mapping_is_stale(row, DEST_ACCOUNT_NUM):
                stale.append(f"{kind} {source_id}->{dest_id}")
                del state[kind][source_id]
    if stale:
        print(f"Dropped {len(stale)} resumed id(s) that are not in {DEST_AD_ACCOUNT}.")
        save_state()


def reconcile():
    global ACTIVE_PLAN
    print(f"\n=== Reconcile Migration (DRY_RUN={DRY_RUN}) ===")
    source_account, dest_account = load_source_objects()
    if not DRY_RUN:
        ACTIVE_PLAN = require_plan(PLAN_FILE, TOOL, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT, TARGET_AD_IDS)
        load_state()
    inventory_destination()
    verify_saved_ids()

    already_ok = []
    incomplete = []
    created = []
    failed = []
    gaps = []

    print("\n--- Comparing Source Target Ads ---")
    for source_ad_id in TARGET_AD_IDS:
        ad = source_ads[source_ad_id]
        adset = source_adsets[ad["adset_id"]]
        camp = source_campaigns[ad["campaign_id"]]
        key = (norm_name(camp["name"]), norm_name(adset["name"]), norm_name(ad["name"]))
        if _key_is_ambiguous(key):
            failed.append({
                "source_ad_id": source_ad_id,
                "error": f"Ambiguous destination ads named {key!r}. Refusing to guess.",
            })
            print(f"FAIL {source_ad_id}: ambiguous destination name {key!r}")
            continue
        existing = dest_ads_by_key.get(key)
        if existing and existing.get("has_creative"):
            already_ok.append({
                "source_ad_id": source_ad_id,
                "dest_ad_id": existing["id"],
                "campaign": key[0],
                "adset": key[1],
                "ad": key[2],
                "has_creative": True,
            })
            print(f"OK  {key[2]!r} already in dest ({existing['id']})")
            state["ads"][source_ad_id] = existing["id"]
            continue
        if existing:
            incomplete.append({
                "source_ad_id": source_ad_id,
                "dest_ad_id": existing["id"],
                "campaign": key[0],
                "adset": key[1],
                "ad": key[2],
            })
            print(f"INCOMPLETE {key[2]!r} is in dest ({existing['id']}) without a creative. Not modifying it.")
            continue
        gaps.append((source_ad_id, key, ad))
        print(f"GAP {key[0]!r} / {key[1]!r} / {key[2]!r}")

    if not DRY_RUN:
        extra = unexpected_gaps(ACTIVE_PLAN, [ad_id for ad_id, _key, _ad in gaps])
        if extra:
            raise SystemExit(
                "Destination changed since the dry run. These ads were not in the plan: "
                + ", ".join(extra)
                + ". Nothing was created."
            )

    for source_ad_id, key, ad in gaps:
        if ACTIVE_PLAN is not None and source_ad_id not in set(ACTIVE_PLAN.get("gaps") or []):
            failed.append({
                "source_ad_id": source_ad_id,
                "error": "Did not pass the dry run, so it was not created.",
            })
            print(f"FAIL {source_ad_id}: not in the dry-run plan")
            continue
        try:
            print(f"FILL {key[0]!r} / {key[1]!r} / {key[2]!r}")
            dest_adset_id = ensure_adset(ad["adset_id"], ad["campaign_id"])
            new_creative_id = create_creative_for_ad(source_ad_id, source_ad_name=ad["name"])
            payload = {
                "name": ad["name"],
                "adset_id": dest_adset_id,
                "creative": {"creative_id": new_creative_id},
                "status": "PAUSED",
            }
            if ad.get("tracking_specs"):
                payload["tracking_specs"] = ad["tracking_specs"]
            if ad.get("conversion_domain"):
                payload["conversion_domain"] = ad["conversion_domain"]
            try:
                new_ad = create_ad_with_tos_guard(payload, source_ad_id)
            except Exception as exc:
                if ad.get("tracking_specs") and "tracking" in str(exc).lower():
                    print(f"   Retrying ad {source_ad_id} without tracking_specs ({redact(exc)})")
                    payload.pop("tracking_specs", None)
                    new_ad = create_ad_with_tos_guard(payload, source_ad_id)
                else:
                    raise
            state["ads"][source_ad_id] = new_ad["id"]
            dest_ads_by_key[key] = {
                "id": new_ad["id"],
                "name": ad["name"],
                "has_creative": True,
                "creative_id": new_creative_id,
            }
            created.append({
                "source_ad_id": source_ad_id,
                "dest_ad_id": new_ad["id"],
                "campaign": key[0],
                "adset": key[1],
                "ad": key[2],
            })
            print(f"    Created ad {source_ad_id} -> {new_ad['id']}")
            save_state()
        except Exception as exc:
            failed.append({"source_ad_id": source_ad_id, "error": redact(exc)})
            print(f"FAIL {source_ad_id}: {redact(exc)}")

    # Deduplicate engagement list by id
    seen = set()
    eng_unique = []
    for row in engagement_audiences_skipped:
        if row['id'] in seen:
            continue
        seen.add(row['id'])
        eng_unique.append(row)

    report = {
        'dry_run': DRY_RUN,
        'source': SOURCE_AD_ACCOUNT,
        'dest': DEST_AD_ACCOUNT,
        'source_name': source_account.get('name'),
        'dest_name': dest_account.get('name'),
        'already_present': already_ok,
        'incomplete': incomplete,
        'created': created,
        'failed': failed,
        'engagement_audiences_skipped': eng_unique,
        'targeting_gaps': targeting_gaps,
        'ambiguous_names': dest_ambiguous,
        'manual_actions': manual_actions,
        'counts': {
            'target_ads': len(TARGET_AD_IDS),
            'already_present': len(already_ok),
            'incomplete': len(incomplete),
            'created': len(created),
            'failed': len(failed),
            'engagement_audiences_skipped': len(eng_unique),
            'targeting_gaps': len(targeting_gaps),
        },
    }
    report_file = report_path(RUNS_DIR, TOOL)
    write_report(report_file, report)

    print("\n========== SUMMARY ==========")
    print(f"Already present: {len(already_ok)}")
    print(f"Incomplete (left untouched): {len(incomplete)}")
    print(f"Created / would create: {len(created)}")
    print(f"Failed: {len(failed)}")
    tos_fails = [r for r in failed if 'Lead Generation Terms' in r['error'] or '1815089' in r['error'] or '1892181' in r['error']]
    other_fails = [r for r in failed if r not in tos_fails]
    if tos_fails:
        print(f"  Lead Gen TOS blocked: {len(tos_fails)} (accept Page Lead Gen TOS, then re-run)")
    for row in other_fails:
        print(f"  - {row['source_ad_id']}: {row['error']}")
    if tos_fails and not other_fails:
        for row in tos_fails[:5]:
            print(f"  - {row['source_ad_id']}: Lead Gen TOS")
        if len(tos_fails) > 5:
            print(f"  - ... and {len(tos_fails) - 5} more")

    print(f"\n========== ENGAGEMENT AUDIENCES (skipped — recreate manually) ==========")
    if not eng_unique:
        print("None encountered during this run.")
    else:
        for row in eng_unique:
            print(f"  - {row['name']} | subtype={row.get('subtype')} | id={row['id']}")

    if targeting_gaps:
        print("\n========== TARGETING GAPS (ad set created without these audiences) ==========")
        seen_gaps = set()
        for row in targeting_gaps:
            marker = (row["audience_id"], row["placement"])
            if marker in seen_gaps:
                continue
            seen_gaps.add(marker)
            print(f"  - {row['audience_id']} dropped from {row['placement']}")

    if manual_actions:
        print("\n========== MANUAL ACTIONS REQUIRED ==========")
        for note in manual_actions:
            print(f"  - {note}")

    print(f"\nFull report written to {report_file}")
    if DRY_RUN:
        write_plan(
            PLAN_FILE,
            TOOL,
            SOURCE_AD_ACCOUNT,
            DEST_AD_ACCOUNT,
            TARGET_AD_IDS,
            source_account.get("name"),
            dest_account.get("name"),
            gaps=[ad_id for ad_id, _key, _ad in gaps],
        )
        print("Dry-run plan saved. --confirm may create only these gaps.")
        print("The plan expires in 24 hours.")
        print(f"Plan: {PLAN_FILE}")
    print("Done.")
    if failed or incomplete:
        raise SystemExit(1)


def apply_from_meta():
    global SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT, TARGET_AD_IDS
    global SOURCE_ACCOUNT_NUM, DEST_ACCOUNT_NUM, DRY_RUN
    global STATE_FILE, PLAN_FILE, ACTIVE_PLAN
    SOURCE_AD_ACCOUNT = migration.SOURCE_AD_ACCOUNT
    DEST_AD_ACCOUNT = migration.DEST_AD_ACCOUNT
    TARGET_AD_IDS = migration.TARGET_AD_IDS
    SOURCE_ACCOUNT_NUM = migration.SOURCE_ACCOUNT_NUM
    DEST_ACCOUNT_NUM = migration.DEST_ACCOUNT_NUM
    DRY_RUN = migration.DRY_RUN
    STATE_FILE = state_path(RUNS_DIR, TOOL, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT)
    PLAN_FILE = plan_path(RUNS_DIR, TOOL, SOURCE_AD_ACCOUNT, DEST_AD_ACCOUNT, TARGET_AD_IDS)
    ACTIVE_PLAN = None
    engagement_audiences_skipped.clear()
    manual_actions.clear()
    targeting_gaps.clear()
    dest_ambiguous.clear()
    for key in state:
        state[key].clear()
    os.makedirs(RUNS_DIR, exist_ok=True)


if __name__ == '__main__':
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Reconcile a Meta copy by name. Dry-run unless --confirm, which requires a fresh dry run."
    )
    parser.add_argument("--source", required=True)
    parser.add_argument("--dest", required=True)
    parser.add_argument("--ad-id", action="append", default=[])
    parser.add_argument("--ad-ids-file")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Create paused gaps. Requires a dry run of this exact list in the last 24 hours.",
    )
    args = parser.parse_args()
    try:
        ids = read_ad_ids(args.ad_id, args.ad_ids_file)
        migration.apply_job(args.source, args.dest, ids, dry_run=not args.confirm)
        apply_from_meta()
        reconcile()
    except SystemExit:
        raise
    except Exception as exc:
        sys.exit(redact(exc))
