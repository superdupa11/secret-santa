#!/usr/bin/env bash
# Build Secret Santa on the Unraid server and (re)start its container.
#
#   ./deploy-unraid.sh              copy the code, build the image, recreate the container
#   ./deploy-unraid.sh --push-env   also replace the server's settings file with this folder's .env
#   ./deploy-unraid.sh --stop       stop and remove the container (the saved draw stays in data/)
#
# Your server's details go in deploy.local next to this script (git ignores it), as KEY=value lines:
#   SANTA_IP       the container's own address on the network (required)
#   UNRAID_HOST    the ssh name of the server; "unraid" by default
#   SANTA_DIR      where it keeps everything; /mnt/user/appdata/SecretSanta by default
#   SANTA_NETWORK  the Docker network; br0 by default
#   SANTA_TZ       the time zone reminders follow, such as America/New_York; UTC by default
#
# In SANTA_DIR on the server:
#   src/               the code the image is built from
#   data/              the saved draw (state.dat), owned by nobody:users
#   secret-santa.env   the settings (Mailtrap keys, relay inbox, ADMIN_PASSWORD), mode 600
# The first deploy copies this folder's .env there; later deploys leave it alone unless --push-env.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
if [[ -f "$HERE/deploy.local" ]]; then source "$HERE/deploy.local"; fi

HOST="${UNRAID_HOST:-unraid}"
NAME="secret-santa"
IP="${SANTA_IP:?Set SANTA_IP in deploy.local: the address the container gets on the network}"
PORT=8765
BASE="${SANTA_DIR:-/mnt/user/appdata/SecretSanta}"
NETWORK="${SANTA_NETWORK:-br0}"
TIMEZONE="${SANTA_TZ:-UTC}"

if [[ "${1:-}" == "--stop" ]]; then
  ssh "$HOST" "docker rm -f $NAME >/dev/null 2>&1 && echo 'Stopped and removed $NAME. The saved draw is still in $BASE/data.' || echo '$NAME was not running.'"
  exit 0
fi

echo "Copying the code to $HOST:$BASE/src"
ssh "$HOST" "mkdir -p '$BASE/src' '$BASE/data' && chown 99:100 '$BASE/data' && chmod 700 '$BASE/data'"
rsync -a --delete "$HERE/Dockerfile" "$HERE/.dockerignore" "$HERE"/{app,santa,mailer,relay,store}.py \
  "$HERE/index.html" "$HOST:$BASE/src/"

if [[ "${1:-}" == "--push-env" ]] || ! ssh "$HOST" "test -f '$BASE/secret-santa.env'"; then
  [[ -f "$HERE/.env" ]] || { echo "No .env here to copy; create $BASE/secret-santa.env on the server." >&2; exit 1; }
  echo "Copying .env to $BASE/secret-santa.env"
  rsync -a "$HERE/.env" "$HOST:$BASE/secret-santa.env"
fi
ssh "$HOST" "chown 99:100 '$BASE/secret-santa.env' && chmod 600 '$BASE/secret-santa.env'"

echo "Building the image"
ssh "$HOST" "docker build -q -t $NAME:latest '$BASE/src' >/dev/null"

echo "Starting $NAME at http://$IP:$PORT"
ssh "$HOST" "docker rm -f $NAME >/dev/null 2>&1 || true; docker run -d --name $NAME \
  --network '$NETWORK' --ip $IP --restart unless-stopped \
  -e TZ='$TIMEZONE' -e ENV_FILE=/config/secret-santa.env \
  -v '$BASE/data':/data -v '$BASE/secret-santa.env':/config/secret-santa.env:ro \
  --label net.unraid.docker.webui='http://[IP]:[PORT:$PORT]/' \
  --label net.unraid.docker.icon='https://raw.githubusercontent.com/twitter/twemoji/master/assets/72x72/1f381.png' \
  $NAME:latest >/dev/null"

# Old builds of this image only (labelled in the Dockerfile); nothing else on the server is touched.
ssh "$HOST" "docker images -q -f dangling=true -f label=app=$NAME | xargs -r docker rmi >/dev/null 2>&1 || true"

for _ in $(seq 1 20); do
  state="$(ssh "$HOST" "docker inspect -f '{{.State.Health.Status}}' $NAME 2>/dev/null" || true)"
  [[ "$state" == "healthy" ]] && break
  sleep 3
done
echo "Health: ${state:-unknown}"
ssh "$HOST" "docker logs --tail 20 $NAME"
