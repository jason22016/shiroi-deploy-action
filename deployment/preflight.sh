#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
run_id=${1:?Run id required}
[[ "$run_id" =~ ^[0-9]+$ ]]
root=$HOME/site-update-backups
backup=$root/$run_id
compose_dir=$HOME/mx-space/core
record_dir=$compose_dir/data/mx-space/site-deployment
incoming=/tmp/private-update-preflight-$run_id
mkdir -p "$root"
exec 9>"$root/operation.lock"
flock -w 120 9
test ! -e "$backup" && test ! -L "$backup"
# Freeze the accepted baseline against site-deployment/current.json (or legacy verification baseline before first install).
mx_state=$(docker inspect mx-server --format '{{.State.Running}} {{.State.Paused}} {{.State.Restarting}} {{.State.Status}} {{.Image}}')
legacy_baseline_image=$(docker image inspect jason-core-verification:36262517016 --format '{{.Id}}' 2>/dev/null || true)
python3 - "$mx_state" "$record_dir" "$root" "$legacy_baseline_image" <<'PY'
import json, os, pathlib, re, stat, sys

state_parts = sys.argv[1].split()
if len(state_parts) != 5:
  raise SystemExit(f'Unexpected mx-server inspect state output: {sys.argv[1]!r}')
mx_running, mx_paused, mx_restarting, mx_status, actual_image = state_parts
if mx_running != 'true' or mx_paused != 'false' or mx_restarting != 'false' or mx_status != 'running':
  raise SystemExit(
    f'ERROR: mx-server container is not running '
    f'(status={mx_status}, running={mx_running}, paused={mx_paused}, restarting={mx_restarting})'
  )

record_dir = pathlib.Path(sys.argv[2])
backup_root = pathlib.Path(sys.argv[3])
legacy_image = sys.argv[4].strip()
sha_re = re.compile(r'^sha256:[a-f0-9]{64}$')
legacy_tag = 'jason-core-verification:36262517016'

if not sha_re.fullmatch(actual_image):
  raise SystemExit(f'Invalid running mx-server image id: {actual_image!r}')

def lstat_optional(path):
  try:
    return os.lstat(path)
  except FileNotFoundError:
    return None
  except OSError as exc:
    raise SystemExit(f'Failed to inspect {path}: {exc}') from exc

def read_regular_text(path):
  st = os.lstat(path)
  if not stat.S_ISREG(st.st_mode):
    raise ValueError(f'Not a regular file: {path}')
  return path.read_text(encoding='utf-8')

current_path = record_dir / 'current.json'
token_path = record_dir / 'github-token'
record_dir_st = lstat_optional(record_dir)
current_st = None
token_st = None

if record_dir_st is not None:
  if not stat.S_ISDIR(record_dir_st.st_mode):
    raise SystemExit(f'Deployment record directory is not a regular directory: {record_dir}')
  current_st = lstat_optional(current_path)
  token_st = lstat_optional(token_path)
  if token_st is not None and not stat.S_ISREG(token_st.st_mode):
    raise SystemExit(f'Deployment credential is not a regular file: {token_path}')

if current_st is not None:
  if not stat.S_ISREG(current_st.st_mode):
    raise SystemExit(f'Deployment record is not a regular file: {current_path}')
  try:
    record = json.loads(current_path.read_text(encoding='utf-8'))
  except Exception as exc:
    raise SystemExit(f'Failed to parse {current_path}: {exc}') from exc
  if not isinstance(record, dict):
    raise SystemExit(f'Invalid deployment record format in {current_path}')
  expected_image = record.get('imageId')
  if not isinstance(expected_image, str) or not sha_re.fullmatch(expected_image):
    raise SystemExit(f'Invalid or missing imageId in {current_path}')
  baseline_source = str(current_path)
else:
  if token_st is not None:
    raise SystemExit(
      f'Missing {current_path} while {token_path} exists; refusing legacy baseline fallback'
    )
  if not sha_re.fullmatch(legacy_image):
    raise SystemExit(
      f'ERROR: Missing {current_path} and fallback image {legacy_tag} is unavailable'
    )
  expected_image = legacy_image
  baseline_source = legacy_tag

if actual_image != expected_image:
  snapshot_parents = {}
  if backup_root.is_dir():
    for entry in backup_root.iterdir():
      if not re.fullmatch(r'[0-9]+', entry.name):
        continue
      try:
        entry_st = os.lstat(entry)
        if not stat.S_ISDIR(entry_st.st_mode):
          continue
        if read_regular_text(entry / 'status').strip() != 'verified':
          continue
        snap_id = read_regular_text(entry / 'snapshot-image-id').strip()
        before_data = json.loads(read_regular_text(entry / 'core-before.json'))
        if (
          not isinstance(before_data, list)
          or len(before_data) != 1
          or not isinstance(before_data[0], dict)
        ):
          continue
        before_id = before_data[0].get('Image')
        if not isinstance(before_id, str):
          continue
        before_id = before_id.strip()
      except Exception:
        continue
      if sha_re.fullmatch(snap_id) and sha_re.fullmatch(before_id):
        snapshot_parents.setdefault(snap_id, set()).add(before_id)

  seen = set()
  stack = [actual_image]
  matched = False
  while stack:
    img = stack.pop()
    if img in seen:
      continue
    seen.add(img)
    for parent in snapshot_parents.get(img, ()):
      if parent == expected_image:
        matched = True
        break
      if parent not in seen:
        stack.append(parent)
    if matched:
      break

  if not matched:
    raise SystemExit(
      f'Running mx-server image {actual_image} does not match accepted baseline '
      f'{expected_image} from {baseline_source}'
    )
PY
mkdir -m 700 "$backup"
docker inspect mx-server > "$backup/core-before.json"
docker inspect mongo redis --format '{{.Name}} {{.Id}} {{.State.StartedAt}}' > "$backup/databases-before.txt"
pm2 jlist > "$backup/pm2-before.json"
readlink -f "$HOME/shiro/server.js" > "$backup/shiro-entry-before"
sha256sum "$compose_dir/docker-compose.yml" "$HOME/shiro/.env" "$HOME/shiro/ecosystem.config.js" "$(cat "$backup/shiro-entry-before")" > "$backup/config-before.sha256"
cp -p "$compose_dir/docker-compose.yml" "$backup/docker-compose.original.yml"
curl -fsS --max-time 20 http://127.0.0.1:2333/api/v2 > "$backup/core-health-before.json"
curl -fsS --max-time 20 http://127.0.0.1:2333/proxy/qaqdmin > "$backup/admin-before.html"
docker exec mx-server sh -c 'cd /app && find admin -type f -print0 | sort -z | xargs -0 sha256sum' > "$backup/admin-files-before.sha256"
# Check space before creating the snapshot and backup archives.
image_bytes=$(docker image inspect "$(docker inspect mx-server --format '{{.Image}}')" --format '{{.Size}}')
data_bytes=$(du -sb "$compose_dir/data/mx-space" | cut -f1)
python3 - "$backup" "$image_bytes" "$data_bytes" <<'PY'
import os,sys
s=os.statvfs(sys.argv[1]);assert s.f_bavail*s.f_frsize > 2*int(sys.argv[2])+2*int(sys.argv[3])+2*1024**3,'Insufficient free space for verified rollback'
PY
mkdir "$backup/record-before"
if test -d "$record_dir"; then
  echo yes > "$backup/record-dir-existed"
  for name in github-token current.json; do
    if test -f "$record_dir/$name"; then cp -p "$record_dir/$name" "$backup/record-before/$name"; fi
  done
else echo no > "$backup/record-dir-existed"; fi
# Commit captures the current container layer, including any button-installed Admin.
snapshot=jason-core-private-update-backup:$run_id
docker commit mx-server "$snapshot" > "$backup/snapshot-image-id"
printf '%s\n' "$snapshot" > "$backup/snapshot-image"
docker save "$snapshot" | gzip -1 > "$backup/core-snapshot.tar.gz"
gzip -t "$backup/core-snapshot.tar.gz"
# Live access logs may change while archiving; tar status 1 does not invalidate the archive.
tar -czf "$backup/data-before.tar.gz" -C "$compose_dir/data" mx-space 2> "$backup/data-backup.log" || test "$?" = 1
tar -tzf "$backup/data-before.tar.gz" >/dev/null
docker exec -i mongo mongosh --quiet < "$incoming/content-fingerprint.js" | sha256sum > "$backup/content-before.sha256"
docker exec mongo mongodump --archive --gzip > "$backup/mongo-before.archive.gz" 2> "$backup/mongodump.log"
test -s "$backup/mongo-before.archive.gz"
gzip -t "$backup/mongo-before.archive.gz"
# Restore into a disposable, network-isolated MongoDB, never the live database.
check=mongo-private-update-restore-$run_id
cleanup() { docker rm -f "$check" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --rm --network none --name "$check" "$(docker inspect mongo --format '{{.Image}}')" --bind_ip 127.0.0.1 >/dev/null
ready=0
for attempt in $(seq 1 30); do
  if docker exec "$check" mongosh --quiet --eval 'quit(db.adminCommand({ping:1}).ok ? 0 : 1)' >/dev/null 2>&1; then ready=1; break; fi
  sleep 2
done
test "$ready" = 1
docker exec -i "$check" mongorestore --archive --gzip < "$backup/mongo-before.archive.gz" > "$backup/mongorestore-check.log" 2>&1
docker exec -i "$check" mongosh --quiet < "$incoming/content-fingerprint.js" | sha256sum > "$backup/content-restored.sha256"
cmp "$backup/content-before.sha256" "$backup/content-restored.sha256"
cleanup
trap - EXIT
cp "$incoming/rollback.sh" "$backup/rollback.sh"
cp "$incoming/content-fingerprint.js" "$backup/content-fingerprint.js"
chmod 700 "$backup/rollback.sh"
python3 - "$backup" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[1]);before=json.loads((p/'core-before.json').read_text())[0]
env={k:v.replace('$','$$') for k,v in (x.split('=',1) for x in before['Config'].get('Env',[]))};env['MX_ADMIN_DEPLOY_MANAGED']=env.get('MX_ADMIN_DEPLOY_MANAGED')
(p/'compose.rollback.yml').write_text(json.dumps({'services':{'app':{'image':(p/'snapshot-image').read_text().strip(),'environment':env}}}))
PY
# Confirm Docker can start the snapshot independently and read exactly the old Admin files.
docker run --rm --network none --entrypoint sh "$snapshot" -c 'cd /app && node --check main.mjs && find admin -type f -print0 | sort -z | xargs -0 sha256sum' > "$backup/admin-files-snapshot.sha256"
cmp "$backup/admin-files-before.sha256" "$backup/admin-files-snapshot.sha256"
sha256sum -c "$backup/config-before.sha256" >/dev/null
docker inspect mongo redis --format '{{.Name}} {{.Id}} {{.State.StartedAt}}' > "$backup/databases-after.txt"
cmp "$backup/databases-before.txt" "$backup/databases-after.txt"
printf 'verified\n' > "$backup/status"
echo "PASS: backup $run_id includes exact running application snapshot, configuration, data files and a successfully restored isolated MongoDB backup"
