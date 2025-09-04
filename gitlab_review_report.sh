#!/usr/bin/env bash
set -euo pipefail

: "${GITLAB_HOST:?set GITLAB_HOST}"
: "${GITLAB_TOKEN:?set GITLAB_TOKEN}"
: "${GROUP_PATH:?set GROUP_PATH}"
STATE="${STATE:-merged}"
SINCE="${SINCE:-}"
UNTIL="${UNTIL:-}"
WORKERS="${WORKERS:-16}"
SKIP_APPROVALS="${SKIP_APPROVALS:-0}"  # 1 to skip approvals for speed

hdr=(-H "PRIVATE-TOKEN: ${GITLAB_TOKEN}")
api() { curl -sS "${hdr[@]}" "$@"; }

tmpdir="$(mktemp -d)"
mrs_json="$tmpdir/mrs.jsonl"
touch "$mrs_json"

# 1) Pull all MRs from group (pagination)
page=1
while :; do
  url="${GITLAB_HOST}/api/v4/groups/${GROUP_PATH}/merge_requests?per_page=100&page=${page}&scope=all&state=${STATE}"
  [[ -n "$SINCE" ]] && url="${url}&updated_after=${SINCE}"
  [[ -n "$UNTIL" ]] && url="${url}&updated_before=${UNTIL}"
  data="$(api "$url")"
  count="$(jq 'length' <<<"$data")"
  [[ "$count" -eq 0 ]] && break
  jq -c '.[] | {project_id, iid, author: .author.username}' <<<"$data" >> "$mrs_json"
  page=$((page+1))
done

total_mrs="$(wc -l < "$mrs_json" | tr -d ' ')"
echo "# MR scanned: $total_mrs" 1>&2
[[ "$total_mrs" -eq 0 ]] && { echo "username,total_reviewed_MRs,total_comments,total_approvals,avg_comments_per_MR"; exit 0; }

# 2) For each MR, fetch notes (comments) and approvals (optional)
notes_out="$tmpdir/notes.csv"
approvals_out="$tmpdir/approvals.csv"
: >"$notes_out"
: >"$approvals_out"

fetch_one() {
  line="$1"
  project_id="$(jq -r '.project_id' <<<"$line")"
  iid="$(jq -r '.iid' <<<"$line")"
  author="$(jq -r '.author' <<<"$line")"
  key="${project_id}#${iid}"

  # notes
  page_n=1
  while :; do
    url="${GITLAB_HOST}/api/v4/projects/${project_id}/merge_requests/${iid}/notes?per_page=100&page=${page_n}"
    data="$(api "$url")"
    c="$(jq 'length' <<<"$data")"
    [[ "$c" -eq 0 ]] && break
    jq -r --arg author "$author" --arg key "$key" '
      .[] | select(.system|not)
         | select(.author.username != $author)
         | "\(.author.username),\($key)"
    ' <<<"$data" >> "'$notes_out'"
    page_n=$((page_n+1))
  done

  # approvals
  if [[ "$SKIP_APPROVALS" -eq 0 ]]; then
    url="${GITLAB_HOST}/api/v4/projects/${project_id}/merge_requests/${iid}/approvals"
    data="$(api "$url")"
    jq -r --arg key "$key" '
      .approved_by[]?.user.username
      | select(. != null)
      | "\(.),\($key)"
    ' <<<"$data" >> "'$approvals_out'" || true
  fi
}

export -f fetch_one
export GITLAB_HOST GITLAB_TOKEN notes_out approvals_out
export -f api

# parallel
if command -v gnu_parallel >/dev/null 2>&1; then
  gnu_parallel -j "$WORKERS" fetch_one ::"$mrs_json"
else
  # xargs parallel
  xargs -I{} -P "$WORKERS" bash -lc 'fetch_one "$@"' _ < "$mrs_json"
fi

# 3) Aggregate
# notes.csv: username,project#iid
# approvals.csv: username,project#iid

# reviewed_MRs by user (from notes + approvals, unique MRs)
{
  cat "$notes_out" "$approvals_out" 2>/dev/null || true
} | awk -F',' '{print $1","$2}' | sort -u \
  | awk -F',' '{cnt[$1]++} END{for (u in cnt) print u","cnt[u]}' \
  | sort -t',' -k2,2nr > "$tmpdir/reviewed_mrs.csv"

# total comments per user
if [[ -s "$notes_out" ]]; then
  awk -F',' '{cnt[$1]++} END{for (u in cnt) print u","cnt[u]}' "$notes_out" \
    | sort -t',' -k2,2nr > "$tmpdir/comments.csv"
else
  : > "$tmpdir/comments.csv"
fi

# total approvals per user
if [[ -s "$approvals_out" ]]; then
  awk -F',' '{cnt[$1]++} END{for (u in cnt) print u","cnt[u]}' "$approvals_out" \
    | sort -t',' -k2,2nr > "$tmpdir/approvals.csv"
else
  : > "$tmpdir/approvals.csv"
fi

# avg comments per reviewed MR
# join files safely
join_csv() {
  # usage: join_csv left.csv right.csv -> username,left_val,right_val
  awk -F',' 'NR==FNR {a[$1]=$2; next} {b=$2; printf "%s,%s,%s\n",$1,(($1 in a)?a[$1]:0),b}' "$1" "$2"
}

# Make a user index from union of users
cut -d',' -f1 "$tmpdir/reviewed_mrs.csv" "$tmpdir/comments.csv" "$tmpdir/approvals.csv" \
  | sort -u > "$tmpdir/users.txt"

# Build maps
awk -F',' 'NR==FNR{m[$1]=$2;next} {u=$0; print u","((u in m)?m[u]:0)}' "$tmpdir/reviewed_mrs.csv" "$tmpdir/users.txt" > "$tmpdir/u_reviewed.csv"
awk -F',' 'NR==FNR{m[$1]=$2;next} {u=$0; print u","((u in m)?m[u]:0)}' "$tmpdir/comments.csv" "$tmpdir/users.txt"  > "$tmpdir/u_comments.csv"
awk -F',' 'NR==FNR{m[$1]=$2;next} {u=$0; print u","((u in m)?m[u]:0)}' "$tmpdir/approvals.csv" "$tmpdir/users.txt" > "$tmpdir/u_approvals.csv"

# Merge all
paste -d',' "$tmpdir/u_reviewed.csv" "$tmpdir/u_comments.csv" "$tmpdir/u_approvals.csv" \
| awk -F',' '{
  user=$1;
  reviewed=$2;
  comments=$4;
  approvals=$6;
  avg=(reviewed>0)?(comments/reviewed):0;
  printf "%s,%d,%d,%d,%.2f\n", user, reviewed, comments, approvals, avg
}' \
| sort -t',' -k2,2nr -k3,3nr \
| awk 'BEGIN{print "username,total_reviewed_MRs,total_comments,total_approvals,avg_comments_per_MR"}{print}'
