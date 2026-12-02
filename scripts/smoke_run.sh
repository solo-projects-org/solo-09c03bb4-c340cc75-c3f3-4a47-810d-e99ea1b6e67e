#!/usr/bin/env bash
# End-to-end smoke run against a real gunicorn process (same /app + /data
# layout as the Docker image). Covers the required scenarios:
#   1) cross-midnight window evaluation (ok / broken / pending)
#   2) arrival recorded while a handover form is being corrected, plus a
#      failed replacement that must preserve the original form.
set -euo pipefail

BASE=${BASE:-http://127.0.0.1:8000}
WORK=$(mktemp -d)
COOKIE="$WORK/cookie.txt"
trap 'rm -rf "$WORK"' EXIT

# Extract the CSRF token embedded in a rendered form.
csrf() {
  python3 - "$1" <<'PY'
import re, sys
html = open(sys.argv[1], encoding="utf-8").read()
m = re.search(r'name="csrf_token" value="([^"]+)"', html)
print(m.group(1) if m else "")
PY
}

get() { curl -s -b "$COOKIE" -c "$COOKIE" "$BASE$1"; }
post() { # post PATH DATA...
  local path=$1; shift
  curl -s -o /dev/null -w "%{http_code}" -b "$COOKIE" -c "$COOKIE" \
    -X POST "$BASE$path" "$@"
}

echo "== health =="
curl -s "$BASE/healthz"; echo

echo "== import sample agreements =="
get /agreements/import > "$WORK/page.html"
TOKEN=$(csrf "$WORK/page.html")
code=$(post /agreements/import-sample -F "csrf_token=$TOKEN")
echo "import-sample HTTP $code"

echo "== register actual arrivals (incl. cross-midnight 25:20=1520) =="
get /arrivals > "$WORK/page.html"; TOKEN=$(csrf "$WORK/page.html")
post /arrivals -F "csrf_token=$TOKEN" -F stop=中央站 -F arr_route=A -F arr_trip=A1 -F arrival_min=23:58
echo " <- A1 arrival 23:58"
post /arrivals -F "csrf_token=$TOKEN" -F stop=中央站 -F arr_route=A -F arr_trip=A3 -F arrival_min=1520
echo " <- A3 arrival 1520 (25:20)"
post /arrivals -F "csrf_token=$TOKEN" -F stop=东门 -F arr_route=B -F arr_trip=B1 -F arrival_min=1444
echo " <- B1 arrival 1444"

echo "== handover forms: ok / broken(covered,no bus) / pending(partial) =="
get /forms > "$WORK/page.html"; TOKEN=$(csrf "$WORK/page.html")
printf 'conn_trip,departure_min\nB1,1445\n' > "$WORK/d1.csv"
printf 'conn_trip,departure_min\n' > "$WORK/empty.csv"
printf 'conn_trip,departure_min\n' > "$WORK/partial.csv"
post /forms -F "csrf_token=$TOKEN" -F form_no=FB1 -F stop=中央站 -F conn_route=B \
  -F range_start=1441 -F range_end=1453 -F "departures=@$WORK/d1.csv;filename=d1.csv"
echo " <- FB1 full cover with B1 (A1 ok)"
post /forms -F "csrf_token=$TOKEN" -F form_no=FB2 -F stop=中央站 -F conn_route=B \
  -F range_start=1520 -F range_end=1530 -F "departures=@$WORK/empty.csv;filename=empty.csv"
echo " <- FB2 full cover zero trips (A3 broken)"
post /forms -F "csrf_token=$TOKEN" -F form_no=FC1 -F stop=东门 -F conn_route=C \
  -F range_start=1449 -F range_end=1452 -F "departures=@$WORK/partial.csv;filename=partial.csv"
echo " <- FC1 partial cover (B1->C pending)"

echo "== overlap must be rejected, adjacent accepted =="
overlap=$(post /forms -F "csrf_token=$TOKEN" -F form_no=FBX -F stop=中央站 -F conn_route=B \
  -F range_start=1453 -F range_end=1460 -F "departures=@$WORK/empty.csv;filename=empty.csv")
echo "overlapping form HTTP $overlap (expect 302 redirect with flash, row not created)"
adj=$(post /forms -F "csrf_token=$TOKEN" -F form_no=FB3 -F stop=中央站 -F conn_route=B \
  -F range_start=1454 -F range_end=1460 -F "departures=@$WORK/empty.csv;filename=empty.csv")
echo "adjacent form HTTP $adj (expect 302, created)"

echo "== review page verdicts and per-stop counters =="
get /review > "$WORK/review.html"
python3 - "$WORK/review.html" <<'PY'
import sys
html = open(sys.argv[1], encoding="utf-8").read()
for label, needle in [
    ("ok pill", 'class="pill ok"'),
    ("broken pill", 'class="pill bad"'),
    ("pending pill", 'class="pill status-checked"'),
    ("gap wording", "缺口"),
]:
    print(f"{label}: {html.count(needle)} occurrence(s)")
assert 'class="pill ok"' in html and 'class="pill bad"' in html and 'class="pill status-checked"' in html
print("review page contains all three statuses")
PY

echo "== scenario 2: correct FB1; record another arrival while editing =="
post /arrivals -F "csrf_token=$TOKEN" -F stop=中央站 -F arr_route=A -F arr_trip=A2 -F arrival_min=1480
echo " <- A2 arrival 1480 saved during correction"
get "/forms/replace?form_no=FB1" > "$WORK/replace.html"
TOKEN=$(csrf "$WORK/replace.html")
printf 'conn_trip,departure_min\nB9,1500\n' > "$WORK/bad.csv"
bad=$(post /forms/replace -F "csrf_token=$TOKEN" -F form_no=FB1 -F stop=中央站 -F conn_route=B \
  -F range_start=1441 -F range_end=1453 -F "departures=@$WORK/bad.csv;filename=bad.csv")
echo "failed replacement HTTP $bad (B9 outside range); original FB1 must stay"
get /forms > "$WORK/forms.html"
python3 - "$WORK/forms.html" <<'PY'
import sys
html = open(sys.argv[1], encoding="utf-8").read()
assert "FB1" in html and "FB2" in html
print("original forms still listed after failed replacement")
PY
get "/forms/replace?form_no=FB1" > "$WORK/replace.html"; TOKEN=$(csrf "$WORK/replace.html")
printf 'conn_trip,departure_min\nB1,1445\nB2,1450\n' > "$WORK/good.csv"
good=$(post /forms/replace -F "csrf_token=$TOKEN" -F form_no=FB1 -F stop=中央站 -F conn_route=B \
  -F range_start=1441 -F range_end=1453 -F "departures=@$WORK/good.csv;filename=good.csv")
echo "successful replacement HTTP $good"
get /forms/1 > "$WORK/detail.html"
python3 - "$WORK/detail.html" <<'PY'
import sys
html = open(sys.argv[1], encoding="utf-8").read()
assert "B9" not in html and "B2" in html and "B1" in html
print("FB1 replaced wholesale under same form number (B9 rejected, B1/B2 saved)")
PY

echo "== dry-run CLI on the same database (exit 1 = broken agreement exists, expected) =="
set +e
python3 check_dry_run.py --db "$NIGHTBUS_DB" | head -12
dry_rc=${PIPESTATUS[0]}
set -e
echo "check_dry_run exit code: $dry_rc (expect 1 because A3 is broken)"
test "$dry_rc" = "1"

echo "ALL SMOKE CHECKS PASSED"
