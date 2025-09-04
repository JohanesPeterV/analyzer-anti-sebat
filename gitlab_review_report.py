#!/usr/bin/env python3
import argparse, sys, time, math, urllib.parse, re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter, Retry

# -------- HTTP session (pooling) + robust retries --------
SESSION = requests.Session()
_adapter_retry = Retry(
    total=0, connect=0, read=0, backoff_factor=0,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=["GET"],
)
SESSION.mount("https://", HTTPAdapter(max_retries=_adapter_retry))
SESSION.mount("http://", HTTPAdapter(max_retries=_adapter_retry))

def http_get(url, headers, params=None, timeout=30, max_retries=5):
    last_exc = None
    for i in range(max_retries):
        try:
            r = SESSION.get(url, headers=headers, params=params, timeout=timeout)
            if r.status_code == 429 or 500 <= r.status_code < 600:
                retry_after = r.headers.get("Retry-After")
                delay = float(retry_after) if retry_after else (1.5 ** i)
                time.sleep(min(delay, 10))
                last_exc = requests.HTTPError(f"status {r.status_code}")
                continue
            r.raise_for_status()
            return r
        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError,
                requests.exceptions.ConnectionError) as e:
            last_exc = e
            time.sleep(min(1.5 ** i, 10))
            continue
    if last_exc:
        raise last_exc
    raise RuntimeError("http_get exhausted retries")

def paged_get(url, headers, params=None, timeout=30, max_retries=5):
    page = 1
    while True:
        p = dict(params or {})
        p.update({"per_page": 100, "page": page})
        r = http_get(url, headers, p, timeout=timeout, max_retries=max_retries)
        data = None
        for i in range(max_retries):
            try:
                data = r.json()
                break
            except (requests.exceptions.ChunkedEncodingError,
                    requests.exceptions.ContentDecodingError,
                    requests.exceptions.JSONDecodeError,
                    ValueError):
                time.sleep(min(1.5 ** i, 10))
                r = http_get(url, headers, p, timeout=timeout, max_retries=max_retries)
        if data is None:
            data = r.json()
        if not data:
            break
        for item in data:
            yield item
        page += 1

# -------- API helpers (project-scoped) --------
def fetch_project_id_from_path(host, token, project_path, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    encoded = urllib.parse.quote(project_path, safe="")  # encodes '/' -> %2F
    url = f"{host}/api/v4/projects/{encoded}"
    r = http_get(url, headers, timeout=timeout)
    return r.json()["id"]

def fetch_project_mrs(host, token, project_id, state, updated_after=None, updated_before=None, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    params = {"state": state, "scope": "all"}
    if updated_after: params["updated_after"] = updated_after
    if updated_before: params["updated_before"] = updated_before
    url = f"{host}/api/v4/projects/{project_id}/merge_requests"
    yield from paged_get(url, headers, params, timeout=timeout)

def fetch_mr_notes(host, token, project_id, mr_iid, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    url = f"{host}/api/v4/projects/{project_id}/merge_requests/{mr_iid}/notes"
    return list(paged_get(url, headers, {}, timeout=timeout))

def fetch_mr_approvals(host, token, project_id, mr_iid, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    url = f"{host}/api/v4/projects/{project_id}/merge_requests/{mr_iid}/approvals"
    r = http_get(url, headers, timeout=timeout)
    return r.json().get("approved_by", [])

def fetch_project_commits_with_stats(host, token, project_id, since=None, until=None, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    params = {"with_stats": "true"}
    if since: params["since"] = since
    if until: params["until"] = until
    url = f"{host}/api/v4/projects/{project_id}/repository/commits"
    yield from paged_get(url, headers, params, timeout=timeout)

def fetch_mr_changes(host, token, project_id, mr_iid, timeout=30):
    headers = {"PRIVATE-TOKEN": token}
    url = f"{host}/api/v4/projects/{project_id}/merge_requests/{mr_iid}/changes"
    r = http_get(url, headers, timeout=timeout)
    return r.json()

def count_loc_from_diff_text(diff_text: str):
    add = 0
    dele = 0
    for line in diff_text.splitlines():
        if not line:
            continue
        if line.startswith(('+++','---','diff --git','index ')):
            continue
        if line.startswith('+'):
            add += 1
        elif line.startswith('-'):
            dele += 1
    return add, dele

def iso_to_month(iso_str: str) -> str:
    if not iso_str:
        return "unknown"
    m = re.match(r"^(\d{4})-(\d{2})", iso_str)
    return f"{m.group(1)}-{m.group(2)}" if m else "unknown"

# -------- Main --------
def main():
    ap = argparse.ArgumentParser(description="GitLab per-project: review activity + LOC")
    ap.add_argument("--host", required=True)
    ap.add_argument("--token", required=True)
    project_grp = ap.add_mutually_exclusive_group(required=True)
    project_grp.add_argument("--project-id")
    project_grp.add_argument("--project-path")
    ap.add_argument("--state", default="merged", choices=["opened", "closed", "merged", "all"])
    ap.add_argument("--since", dest="updated_after")
    ap.add_argument("--until", dest="updated_before")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--no-approvals", action="store_true")
    ap.add_argument("--loc-by", choices=["email","name","username"], default="username")
    ap.add_argument("--loc-mode", choices=["mr","commits"], default="mr")
    ap.add_argument("--loc-group-by", choices=["none","month"], default="none")
    ap.add_argument("--cumulative", action="store_true")

    args = ap.parse_args()
    host = args.host.rstrip("/")
    token = args.token
    timeout = args.timeout

    project_id = args.project_id
    if not project_id:
        project_id = str(fetch_project_id_from_path(host, token, args.project_path, timeout=timeout))

    mrs = list(fetch_project_mrs(host, token, project_id, args.state, args.updated_after, args.updated_before, timeout=timeout))
    total_mrs = len(mrs)
    print(f"# [review] MR scanned: {total_mrs}", file=sys.stderr)

    comments_count = defaultdict(int)
    approvals_count = defaultdict(int)
    reviewed_mrs = defaultdict(set)

    def process_mr_for_review(mr):
        iid = mr["iid"]
        author_username = mr["author"]["username"]
        key = f"{project_id}#{iid}"
        local_comments, local_approvals = [], []

        try:
            notes = fetch_mr_notes(host, token, project_id, iid, timeout=timeout)
            for n in notes:
                if n.get("system"): continue
                au = n["author"]["username"]
                if au != author_username:
                    local_comments.append(au)
        except Exception:
            pass

        if not args.no_approvals:
            try:
                approvals = fetch_mr_approvals(host, token, project_id, iid, timeout=timeout)
                for entry in approvals:
                    u = (entry.get("user") or {}).get("username")
                    if u: local_approvals.append(u)
            except Exception:
                pass

        return key, local_comments, local_approvals

    if total_mrs and args.loc_group_by=="none":
        report_every = max(1, math.ceil(total_mrs / 40))
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(process_mr_for_review, mr) for mr in mrs]
            processed = 0
            for fut in as_completed(futures):
                key, lcom, lapp = fut.result()
                for au in lcom:
                    comments_count[au] += 1
                    reviewed_mrs[au].add(key)
                for au in lapp:
                    approvals_count[au] += 1
                    reviewed_mrs[au].add(key)
                processed += 1
                if processed % report_every == 0:
                    print(f"# [review] processed {processed}/{total_mrs}", file=sys.stderr)

    loc_add = defaultdict(int)
    loc_del = defaultdict(int)
    loc_add_month = defaultdict(lambda: defaultdict(int))
    loc_del_month = defaultdict(lambda: defaultdict(int))

    if args.loc_mode == "commits":
        for c in fetch_project_commits_with_stats(host, token, project_id, since=args.updated_after, until=args.updated_before, timeout=timeout):
            stats = c.get("stats") or {}
            a = int(stats.get("additions") or 0)
            d = int(stats.get("deletions") or 0)
            if a==0 and d==0: continue
            if args.loc_by=="email":
                k = (c.get("author_email") or c.get("author_name") or "unknown").lower()
            elif args.loc_by=="name":
                k = c.get("author_name") or c.get("author_email") or "unknown"
            else:
                k = c.get("author_name") or c.get("author_email") or "unknown"
            loc_add[k]+=a; loc_del[k]+=d
            if args.loc_group_by=="month":
                mm = iso_to_month(c.get("committed_date") or c.get("created_at") or c.get("authored_date"))
                loc_add_month[k][mm]+=a; loc_del_month[k][mm]+=d
    else:
        def mr_identity(mr):
            author = mr.get("author") or {}
            if args.loc_by=="email":
                return author.get("username") or author.get("name") or "unknown"
            if args.loc_by=="name":
                return author.get("name") or author.get("username") or "unknown"
            return author.get("username") or author.get("name") or "unknown"

        def process_mr_for_loc(mr):
            iid = mr["iid"]
            owner = mr_identity(mr)
            mm = iso_to_month(mr.get("merged_at") or mr.get("updated_at") or mr.get("created_at"))
            try:
                j = fetch_mr_changes(host, token, project_id, iid, timeout=timeout)
                changes = j.get("changes") or []
            except Exception:
                return owner, mm, 0, 0
            adds,dels=0,0
            for ch in changes:
                diff_text = ch.get("diff")
                if not diff_text: continue
                a,d = count_loc_from_diff_text(diff_text)
                adds+=a; dels+=d
            return owner, mm, adds, dels

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(process_mr_for_loc, mr) for mr in mrs]
            for fut in as_completed(futures):
                owner, mm, a, d = fut.result()
                loc_add[owner]+=a; loc_del[owner]+=d
                if args.loc_group_by=="month":
                    loc_add_month[owner][mm]+=a; loc_del_month[owner][mm]+=d

    if args.loc_group_by=="month":
        def sort_month_key(m):
            if m=="unknown": return (9999,99)
            y,mo=m.split("-"); return (int(y),int(mo))
        print("user_key,month,loc_additions,loc_deletions,loc_net,cum_additions,cum_deletions,cum_net")
        for user in sorted(set(loc_add_month.keys())|set(loc_del_month.keys())):
            months = sorted(set(loc_add_month[user].keys())|set(loc_del_month[user].keys()), key=sort_month_key)
            cum_a=cum_d=0
            for mm in months:
                a=loc_add_month[user].get(mm,0); d=loc_del_month[user].get(mm,0)
                cum_a+=a; cum_d+=d
                if args.cumulative:
                    print(f"{user},{mm},{a},{d},{a-d},{cum_a},{cum_d},{cum_a-cum_d}")
                else:
                    print(f"{user},{mm},{a},{d},{a-d},,,")
        return

    users_review = set(comments_count.keys())|set(approvals_count.keys())|set(reviewed_mrs.keys())
    users_loc = set(loc_add.keys())|set(loc_del.keys())
    all_keys = sorted(users_review|users_loc)
    print("user_key,total_reviewed_MRs,total_comments,total_approvals,avg_comments_per_MR,loc_additions,loc_deletions,loc_net")
    for key in all_keys:
        total_reviews = len(reviewed_mrs[key]) if key in reviewed_mrs else 0
        total_comments = comments_count.get(key,0)
        total_approvals = approvals_count.get(key,0)
        avg_comments = (total_comments/total_reviews) if total_reviews else 0.0
        adds = loc_add.get(key,0); dels=loc_del.get(key,0)
        net = adds-dels
        print(f"{key},{total_reviews},{total_comments},{total_approvals},{avg_comments:.2f},{adds},{dels},{net}")

if __name__=="__main__":
    main()
