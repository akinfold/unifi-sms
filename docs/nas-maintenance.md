# UniFi SMS on a NAS: maintenance and troubleshooting

These procedures apply to the [Synology](install-synology.md) and [UGREEN](install-ugreen.md) guides. They assume container **`unifi-sms-app`** and default data volume **`unifi-sms_sms-data`**. The backup script finds the actual mounted volume, including after a restore. Substitute its name in other commands if you changed it.

The installation guides use the public `latest` image. Where a command below uses GHCR, you can use Docker Hub by replacing `ghcr.io/akinfold/unifi-sms` with `docker.io/akinfold/unifi-sms`, keeping the tag. Both registries provide the same release without a login; keep the data volume and other settings unchanged.

## Open a NAS terminal when needed

Synology installation, [backup](#synology-back-up-from-dsm-without-nas-ssh), and upgrades can use the NAS web interface. The terminal procedures below are for UGREEN backups, restore, password recovery, and optional diagnostics. SSH here means a session on the **NAS**, separate from the LTE Pro SSH connection configured in the app.

On Synology, enable SSH under **Control Panel → Terminal & SNMP → Terminal**; see [Synology's Terminal documentation](https://kb.synology.com/en-me/DSM/help/DSM/AdminCenter/system_terminal?version=7). On UGREEN, open **Control Panel → Terminal** and enable SSH; see [UGREEN's SSH guide](https://support.ugnas.com/detail/article/en-US/481). Use an administrator account with permission to run `sudo docker`.

From your computer, connect with your NAS username, address, and configured SSH port:

```sh
ssh -p 22 NAS_ADMIN@NAS_IP
```

Run all subsequent shell commands in that NAS session. Work in a private, writable backup folder on a NAS shared folder, using its real filesystem path. Do not use a public share. You can disable NAS SSH again after maintenance.

## Check the service

```sh
sudo docker ps --filter name=unifi-sms-app
sudo docker inspect unifi-sms-app --format '{{.State.Status}} / {{.State.Health.Status}}'
sudo docker logs --tail 100 unifi-sms-app
```

HTTP health covers the web process and SQLite connectivity. Check the application's inbox for modem errors, pending cleanup, and the last successful scan.

For public support requests, include the app version, platform, installation method, steps to reproduce, and expected and actual results. Use synthetic data. Keep log archives, container logs, backups, and screenshots of real installations private. Follow [SECURITY.md](../SECURITY.md) to report a vulnerability.

## Back up the complete data volume

Back up all of `/data`, including `sms.sqlite3`, any SQLite companion files, `secret-key`, and `known_hosts`. The secret key is needed to decrypt saved device credentials, SMTP passwords, and webhook secrets. If your installation overrides `DJANGO_SECRET_KEY`, preserve that exact value through your existing secret store as well. The file in `/data` does not replace an environment override. Do not print the value in task output or paste it into support requests. The backup also contains SMS and administrator data. By default, the backup contains encrypted credentials alongside their decryption key. Older backups can contain plaintext SMTP passwords. Restrict access, encrypt backups separately, and keep an off-NAS copy.

### Synology: back up from DSM without NAS SSH

This procedure works for both Task Scheduler and Compose installations. Run one backup at a time, and do not upgrade, restore, or change the container while it runs. Choose a backup mode before running the task.

| `MODE` | Use | State after the stop attempt, including errors and normal termination signals |
| --- | --- | --- |
| `regular` | Routine backup | Attempts to restart the original container. Requires it to be running initially. |
| `final` | Last backup before migration or an upgrade with a matching rollback point | Never starts the original container automatically. Accepts an already stopped container. Verify that it is stopped after an error. |

A final backup closes the gap between the snapshot and the last import. Because imports clear device slots, keep the source stopped while the destination is active. If you previously used a backup that restarted the source before migration, compare the last messages on both hosts before deleting anything.

1. In **File Station**, create a private backup folder on a shared folder that only NAS administrators can access. Copy its absolute filesystem location, such as `/volume1/private-backups/unifi-sms`, from **Properties**. Restrict shared-folder permissions first. File modes alone do not set the share's access rules.
2. Open **Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script**. Name it `Back up UniFi SMS`, choose **User: root**, and clear **Enabled**. On **Schedule**, select a one-time run with no repeat where offered.
3. Paste the entire script below into **Task Settings → Run command**. Set `BACKUP_DIR` and `MODE`. Leave the task disabled and run it manually.

```sh
set -eu
PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 077

BACKUP_DIR="/volume1/private-backups/unifi-sms"
MODE="regular"

case "$MODE" in
  regular|final) ;;
  *) echo "MODE must be regular or final." >&2; exit 1 ;;
esac
case "$BACKUP_DIR" in
  /*) ;;
  *) echo "BACKUP_DIR must be an absolute NAS filesystem path." >&2; exit 1 ;;
esac
test -d "$BACKUP_DIR"
test -w "$BACKUP_DIR"
command -v docker >/dev/null
docker info >/dev/null
running=$(docker inspect unifi-sms-app --format '{{.State.Running}}')
if [ "$MODE" = regular ] && [ "$running" != true ]; then
  echo "Regular backup requires a running unifi-sms-app. Use final to keep it stopped." >&2
  exit 1
fi
data_volume=$(docker inspect unifi-sms-app --format '{{range .Mounts}}{{if and (eq .Destination "/data") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}')
if [ -z "$data_volume" ]; then
  echo "No named volume mounted at /data. Check the container mounts." >&2
  exit 1
fi
docker volume inspect "$data_volume" >/dev/null
image_id=$(docker inspect unifi-sms-app --format '{{.Image}}')
docker image inspect "$image_id" >/dev/null
printf 'Mode: %s\nData volume: %s\nInstalled image ID: %s\n' "$MODE" "$data_volume" "$image_id"

backup_file="$BACKUP_DIR/unifi-sms-data-$(date +%Y%m%d-%H%M%S)-$$.tar.gz"
(set -C; : > "$backup_file")
restart_needed=0
stop_attempted=0
backup_valid=0
cleanup() {
  result=$?
  trap - 0
  trap '' HUP INT TERM
  if [ "$MODE" = regular ] && [ "$restart_needed" -eq 1 ]; then
    if ! docker start unifi-sms-app >/dev/null; then
      echo "Restart failed. Check and start unifi-sms-app in Container Manager." >&2
      result=1
    fi
  fi
  if [ "$backup_valid" -ne 1 ]; then
    rm -f "$backup_file"
    echo "Backup failed; the incomplete archive was removed. Do not start a destination from it." >&2
  fi
  if [ "$MODE" = final ] && [ "$stop_attempted" -eq 1 ]; then
    echo "Final mode did not restart the source. Verify that unifi-sms-app is stopped."
    echo "To cancel: stop any destination first, verify the original /data mount, then run:"
    echo "docker start unifi-sms-app"
  fi
  exit "$result"
}
trap cleanup 0
trap 'exit 1' HUP INT TERM
chmod 600 "$backup_file"

# Keep image identity beside the archive; this file contains no environment values.
(set -C; : > "$backup_file.metadata.txt")
{
  printf 'Mode: %s\nData volume: %s\nImage ID: %s\n' "$MODE" "$data_volume" "$image_id"
  docker inspect unifi-sms-app --format 'Configured image: {{.Config.Image}}'
  docker image inspect "$image_id" --format 'Registry digests: {{json .RepoDigests}}'
  docker image inspect "$image_id" --format 'Platform: {{.Os}}/{{.Architecture}}'
} > "$backup_file.metadata.txt"

if [ "$MODE" = regular ]; then restart_needed=1; fi
stop_attempted=1
docker stop -t 45 unifi-sms-app >/dev/null
test "$(docker inspect unifi-sms-app --format '{{.State.Running}}')" = false
docker run --rm --pull=never --network none --name "unifi-sms-backup-$$" --user 0:0 \
  --entrypoint tar \
  --mount "type=volume,source=$data_volume,target=/data,readonly" \
  "$image_id" -czf - -C /data . > "$backup_file"
docker run --rm -i --pull=never --network none --name "unifi-sms-backup-verify-$$" --user 0:0 \
  --entrypoint tar "$image_id" -tzf - < "$backup_file" >/dev/null
backup_valid=1
printf 'Backup created and archive validated: %s\nImage record: %s.metadata.txt\n' "$backup_file" "$backup_file"
exit 0
```

The script creates and checks the archive using the installed image ID. It needs no download. It finds the actual `/data` named volume. Bind mounts are not supported. The output and metadata record the actual volume, image ID, registry digests when available, and platform. Metadata alone does not preserve the image. [Keep a usable previous image](#keep-the-matching-image-available) before deleting the old container or cleaning images.

4. Save the task, accept DSM's root-task warning, and select **Run**. Check for **Backup created and archive validated** and a successful task result. The root-owned archive and metadata have mode `600`. If File Station denies downloading them, grant read access only to the administrator saving the off-NAS copy. Keep other users denied.
5. For `regular`, confirm the container is running and becomes healthy, then check the archive and importer. For `final`, confirm the source remains stopped and keep it stopped through migration or rollback preparation. Save the customized Compose YAML or installation task, its secret-store references, the metadata, and the archive together in protected off-NAS storage.

The cleanup handler removes an invalid archive and attempts the mode-specific recovery. It cannot handle power loss or a forced kill. After an interruption, inspect the container and task result. For `regular`, restore service if necessary. For `final`, **do not start the source** or a destination based on an unvalidated archive. To abandon migration, first stop the destination, confirm the source still mounts its original volume, then start the source. Listing the archive checks that the compressed tar is readable. Use an [isolated rehearsal](#rehearse-a-restore-without-the-worker) to check database integrity and inspect the restored application.

### UGREEN or another NAS: back up over SSH

Open a [NAS SSH session](#open-a-nas-terminal-when-needed). Create a private backup folder using the NAS file manager and note its absolute filesystem path. Start a root shell:

```sh
sudo -i
```

Paste the **same complete backup script above**, with `BACKUP_DIR` set to that folder. It runs on the NAS and exits the root shell when finished. The original data volume remains attached throughout. Set `MODE="regular"` or `MODE="final"` before pasting. Check the resulting container state for that mode, save the configuration and image record, and copy the validated archive to protected off-NAS storage.

To inspect the mounted volume separately, use:

```sh
sudo docker inspect unifi-sms-app --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}'
```

If the SSH session drops, reconnect and inspect the container, backup process, task output, and archive. Do not start a second backup while the first is running. In `regular` mode, start the original container if cleanup did not restart it. In `final` mode, keep it stopped, including after a failure. Never start the destination until the backup has finished and validated. To cancel a final transfer, stop the destination first and use the recovery steps above.

Docker's [volume documentation](https://docs.docker.com/engine/storage/volumes/) describes the underlying backup mechanism. Exporting a container image or copying the project folder is not a substitute for this data backup.

## Keep the matching image available

Before an upgrade or migration, retain the exact image that matches the backup. A mutable `latest` tag in saved YAML does not identify that image. Save the backup metadata together with a verified registry digest or a local copy of the image.

- If the recorded registry digest is available, pull that exact reference on the destination **before stopping service**, for example `sudo docker pull docker.io/akinfold/unifi-sms@sha256:REPLACE_WITH_RECORDED_DIGEST`. Confirm it supports the destination architecture. For an offline check below, set `restore_image` to the locally available image ID or full digest reference.
- To retain an image without relying on registry access, run this on the source in a private backup folder. Replace the ID with **Image ID** from the backup metadata. The archive contains application code, not the `/data` volume.

```sh
(
  set -eu
  umask 077
  image_id="sha256:REPLACE_WITH_RECORDED_IMAGE_ID"
  image_archive="unifi-sms-image-$(date +%Y%m%d-%H%M%S)-$$.tar"
  sudo docker image inspect "$image_id" >/dev/null
  (set -C; : > "$image_archive")
  if ! sudo docker image save "$image_id" > "$image_archive"; then
    rm -f "$image_archive"
    exit 1
  fi
  printf 'Saved image: %s\n' "$image_archive"
)
```

Copy it to protected off-NAS storage. On a replacement host, run `sudo docker image load -i IMAGE_ARCHIVE.tar`, then verify the recorded ID with `sudo docker image inspect IMAGE_ID`. A saved image contains one platform. It cannot change AMD64 code into ARM64 code. For a different architecture, obtain the matching release's supported image from the registry and verify its identity. Do not remove the last usable copy of the previous image during image cleanup.

## Restore or migrate to another NAS

Restore only a trusted backup, into a **new volume**. Keep the existing volumes and container configuration until recovery is verified. For migration, take a validated `MODE="final"` backup and leave the source stopped. Copy the archive, image metadata, configuration, and required secret-store references to a private destination folder. Prepare the [matching image](#keep-the-matching-image-available) locally first. No temporary empty application needs to run.

**A normal container start immediately runs database migrations and the worker.** The worker can import and clear device slots, send SMS, check balance, and deliver pending email and webhooks before you sign in. Restoring an old snapshot can replay deliveries that succeeded after that snapshot. Queued SMS can be sent while less than five minutes old. Expired requests fail, and interrupted `sending` requests become `unknown` without automatic resubmission. Review incomplete sends with recipients and reconcile webhook `event_id` values before enabling real connections. Never retry an uncertain SMS solely because a restored database lacks its result.

### Rehearse a restore without the worker

This procedure also prepares a volume for a deliberate production restore. Use a disposable volume for a rehearsal and keep it separate from the volume you will put into service. A rehearsal does not require the production container to stop. Use a separate data volume for every rehearsal.

1. Open a NAS terminal and change into the private folder containing the backup. Paste the complete block after setting `backup_file` and `restore_image`. Use a locally available image that matches the backup. There is no download or normal application entrypoint. A new volume name includes a timestamp and process ID, and the script refuses an existing name.

```sh
(
  set -eu
  backup_file="unifi-sms-data-YYYYMMDD-HHMMSS-PID.tar.gz"
  restore_image="sha256:REPLACE_WITH_RECORDED_IMAGE_ID"
  restore_volume="unifi-sms-restore-$(date +%Y%m%d-%H%M%S)-$$"
  test -s "$backup_file"
  sudo docker image inspect "$restore_image" >/dev/null
  sudo docker run --rm -i --pull=never --network none \
    --name "unifi-sms-restore-list-$$" --entrypoint tar \
    "$restore_image" -tzf - < "$backup_file" >/dev/null
  if sudo docker volume inspect "$restore_volume" >/dev/null 2>&1; then
    echo "Restore volume already exists; choose a new name." >&2
    exit 1
  fi
  sudo docker volume create "$restore_volume" >/dev/null
  printf 'New restore volume: %s\nRestore image: %s\n' "$restore_volume" "$restore_image"
  sudo docker run --rm -i --pull=never --network none \
    --name "unifi-sms-restore-$$" --user 0:0 --entrypoint sh \
    --mount "type=volume,source=$restore_volume,target=/data,volume-nocopy" \
    "$restore_image" \
    -c 'test -z "$(ls -A /data)" || { echo "Restore volume is not empty" >&2; exit 1; }; tar -xzpf - -C /data && chown -R 10001:10001 /data && chmod 700 /data' \
    < "$backup_file"
  sudo docker run --rm -i --pull=never --network none \
    --name "unifi-sms-restore-check-$$" --entrypoint python \
    --mount "type=volume,source=$restore_volume,target=/data" \
    "$restore_image" - <<'PYTHON'
from pathlib import Path
import sqlite3
root = Path("/data")
assert (root / "sms.sqlite3").is_file(), "Database is missing"
with sqlite3.connect("file:/data/sms.sqlite3?mode=ro", uri=True) as db:
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed"
    assert db.execute("SELECT count(*) FROM django_migrations").fetchone()[0] > 0, "Migration history is missing"
print("SQLite integrity and migration history: OK")
print("Persistent secret file:", "present" if (root / "secret-key").is_file() else "absent; verify the original secret-store override")
print("SSH trust file:", "present" if (root / "known_hosts").is_file() else "absent; check whether the backup had a configured device")
PYTHON
  printf 'Validated restore volume: %s\n' "$restore_volume"
)
```

If any command fails, keep the production mount unchanged and do not start an application on the new volume. The printed volume may be incomplete. Retain it for private diagnosis or remove only that exact disposable volume after confirming no container uses it. Do not delete the original volume. The checks use Python and SQLite directly. They read the database without running migrations or starting the worker. They leave imports, deliveries, credentials, and external connectivity untested. Check that the secret file or the original `DJANGO_SECRET_KEY` override is available. Never generate a replacement to recover encrypted credentials.

2. Optionally inspect the browser interface on a **separate disposable restore** in a test environment with verified isolation from the device, SMTP, webhook destinations, and host services. Block outbound access and any host forwarding before starting. A loopback port mapping alone does not isolate outbound traffic. Skip this optional check if you cannot establish that isolation. Use the matching image and its original secret override when applicable. If the original installation uses `DJANGO_SECRET_KEY`, pass it through a protected environment file with `--env-file /absolute/path/to/private.env` before the image argument. Restrict that file to its owner and never put the secret value in the command or shell history. The command below bypasses the normal entrypoint and starts only the web server.

```sh
sudo docker run --rm --pull=never --name unifi-sms-restore-ui \
  --publish 127.0.0.1:18099:8000 \
  --env DATA_DIR=/data --env ALLOWED_HOSTS=localhost,127.0.0.1 \
  --mount type=volume,source=REPLACE_WITH_DISPOSABLE_VOLUME,target=/data \
  --entrypoint gunicorn sha256:REPLACE_WITH_RECORDED_IMAGE_ID \
  config.wsgi:application --config python:config.gunicorn \
  --bind 0.0.0.0:8000 --workers 1 --threads 4 --access-logfile /dev/null
```

Use a trusted workstation's SSH tunnel to port `18099` if the test host is remote. The command does not run migrations or the worker. Sign in, inspect stored messages and settings, and verify decryption without exposing secret values. Keep the session read-only. Sending an SMS, checking a connection, starting recovery, or updating device information can trigger external requests from the web server. Browser device images may contact `static.ui.com`. Use an isolated browser profile or block that host if the rehearsal must make no external requests. Stop the test container afterward. Discard its volume. Do not promote a copy changed during a rehearsal into production.

### Put a restored volume into service

1. Confirm the final source backup completed successfully and its container remains stopped. On an existing destination, save its configuration and take a final backup before replacing its `/data` mount. Record its old volume and image so you can undo the switch. Review pending outbound jobs and delivery destinations as described above. Continue only when you accept resuming them.
2. For a Compose installation, specify the matching registry digest. For an offline image, give the verified image a local tag with `sudo docker image tag IMAGE_ID unifi-sms:restore-local`, set `image: unifi-sms:restore-local` and `pull_policy: never`, then verify the tag still points to the recorded ID. Declare the restored volume as external so Compose uses the existing volume and fails if the name is wrong. Set `name` to the **Validated restore volume** printed above.

```yaml
volumes:
  sms-data:
    external: true
    name: unifi-sms-restore-YYYYMMDD-HHMMSS-PID
```

Keep the service mount `sms-data:/data`, current host port, environment, and secret references. Update the top-level `volumes` section in the saved Compose file, including for generic Docker hosts. Redeploy through the NAS project editor or run `docker compose -f compose.yaml up -d` with your actual filename and any required overrides. Redeployment must recreate the container. Starting the old stopped container does not change its mount. On a new destination, prepare the configuration from its installation guide with these substitutions before its first deployment.

3. For a Synology Task Scheduler installation, edit the saved task. Set `IMAGE` to the verified digest reference or local image ID. Add `DATA_VOLUME="REPLACE_WITH_VALIDATED_VOLUME"` next to `IMAGE`, substitute the validated volume name, and replace the old mount with `--mount "type=volume,source=$DATA_VOLUME,target=/data"`. Add `docker volume inspect "$DATA_VOLUME" >/dev/null` before `docker run` so a typo stops the task before Docker can create an empty volume. If using a local image ID, replace `docker pull "$IMAGE"` with `docker image inspect "$IMAGE" >/dev/null`. Do not attempt to pull a local ID. Preserve the NAS IP, host port, environment, and secret references. Delete **only** the stopped `unifi-sms-app` container, preserving all volumes, then run the edited task. On a new destination, prepare the task this way before its first run.
4. Check the actual `/data` mount, image identity, health, existing administrator login, archive, credential decryption, importer, and intended delivery destinations. If the administrator setup wizard appears, stop the container and recheck the selected volume and secret. If the device address changed, verify it through **Settings → Device → Change device connection** before enabling access to that device.

Keep the source stopped and preserve its old volume, image, and backups until the destination is verified. If the switch fails, stop the destination first. Confirm the source still uses its original image and volume, then start it only if you intend to resume there. Messages imported on the destination after the switch may exist only in its volume. Reconcile them before abandoning that volume. The backup script finds the current mounted volume automatically.

## Upgrade the image

Choose the procedure for the method you used to install the application. Both preserve data only when the existing `/data` volume remains attached.

### Synology Task Scheduler installation

1. Read the target release notes. [Keep the current image available](#keep-the-matching-image-available), then take a validated `MODE="final"` [backup](#back-up-the-complete-data-volume). Note the actual volume and image from its output. Keep the source stopped until you upgrade or deliberately cancel.
2. Open the saved **Install UniFi SMS** task. Keep `IMAGE="docker.io/akinfold/unifi-sms:latest"` (or the GHCR equivalent). If the task used a fixed version, digest, or local image ID, replace it with the full registry reference for `latest` and restore the `docker pull "$IMAGE"` step. Keep the NAS IP, current host port (default **8098**), and existing volume name unchanged.
3. Before removing the current container, download the current `latest` image. In the NAS SSH session, run `sudo docker pull docker.io/akinfold/unifi-sms:latest`. Alternatively, run `docker pull docker.io/akinfold/unifi-sms:latest` as a separate one-time root task in Task Scheduler. Use the same registry as your installation task. Proceed only after the download succeeds.
4. In **Container Manager → Container**, stop `unifi-sms-app` and delete **only the container**, keeping all data volumes. Do not delete `unifi-sms_sms-data`. If you restored to another volume, preserve that volume instead.
5. Run the edited installation task once. Open `http://NAS_IP:8098` (or your configured host port), sign in with the existing administrator, and check the archive and importer. If a new administrator wizard appears, stop and check the `/data` mount before continuing.

Do not use `docker compose up` to manage a container created by the Task Scheduler `docker run` command. It lacks the Compose project labels. Keep using the task, or deliberately recreate the container as a project with the same data volume.

### Synology or UGREEN Compose project

1. Read the [latest release notes](https://github.com/akinfold/unifi-sms/releases/latest), including migration requirements. [Keep the current image available](#keep-the-matching-image-available), then take a validated `MODE="final"` backup and leave the application stopped until deployment.
2. In the NAS project editor, keep the image as `ghcr.io/akinfold/unifi-sms:latest` or `docker.io/akinfold/unifi-sms:latest`, with `pull_policy: always`. Replace any pinned digest or offline tag and change `pull_policy: never` back to `pull_policy: always` when resuming registry updates. Keep the current host port, container name, `/data` mount, and volume name. Older UGREEN installations may use host port **8080**; an image upgrade does not require changing it.
3. On Synology, use **Project → Details → YAML Configurations** and deploy the edited configuration. On UGREEN, use **Project → ⋯ → Settings → Compose configuration → Redeploy**. Ensure the new image is pulled and the container is recreated; a simple restart keeps the old image.
4. Verify the container's image and health, sign in, and check the archive and next device scan.

If you prefer the NAS SSH terminal, change into the folder containing the project's saved Compose file, then run:

```sh
sudo docker compose -p unifi-sms -f docker-compose.yml pull &&
sudo docker compose -p unifi-sms -f docker-compose.yml up -d &&
sudo docker compose -p unifi-sms -f docker-compose.yml ps
```

Use the actual filename if it differs. This CLI alternative requires the Compose plugin. If unavailable, use the NAS project interface; do not install a second Docker engine.

`latest` tracks the latest stable release. Each installation or redeployment checks the registry. A running container does not update in the background. Reverting the image alone may not undo database migrations. Follow [Roll back to a previous version](#roll-back-to-a-previous-version) to restore the matching image and backup together.

**Do not remove the data volume during an upgrade.** In particular, avoid Synology's project **Clean** action, deletion options that remove volumes, and `docker compose down -v`.

## Roll back to a previous version

Restore the previous image **and its matching pre-upgrade backup**. Starting an older image on a newer database is not a supported rollback procedure. The backup omits later changes. The device may already have cleared newly imported SMS, and a restored queue may repeat a delivery. Preserve the current volume and reconcile those messages and delivery outcomes before switching.

1. Stop the upgraded container and keep any other importer for the same device stopped. Save its configuration. If it can be backed up safely, use `MODE="final"` to retain its current data without restarting it. Otherwise preserve its volume unchanged for recovery.
2. Locate the validated pre-upgrade archive, its image record, original configuration, and exact original secret or secret-store reference. Verify that the previous image is locally available by its recorded digest or load the saved image. Do not use `latest` to select the previous version.
3. Follow [Rehearse a restore without the worker](#rehearse-a-restore-without-the-worker) with that matching previous image and a new volume. Do not reuse the failed upgrade's volume or a rehearsal copy changed through the UI.
4. Follow [Put a restored volume into service](#put-a-restored-volume-into-service) for your Compose project or Synology task. Select the previous image by digest or use the offline image procedure for your installation method. Mount the newly validated volume. Preserve the current host port and required secret references. Only this deliberate start may resume device and delivery access.
5. Verify the actual image and volume, database readability, existing login, credential decryption, archive, and intended worker activity. Keep both versions' volumes and images until the outcome and any post-backup messages are reconciled. To undo the rollback, stop it first and deliberately restore the saved upgraded configuration and its unchanged volume. Do not run both instances together.

## Optional HTTPS access

Use HTTPS for browser, REST API, and MCP access over a network. The supplied NAS YAML serves HTTP on a specified LAN interface. It sends passwords, keys, and SMS without transport encryption. Use HTTP temporarily on a trusted, isolated LAN. For an [SSH tunnel](install-docker.md#access-from-another-computer), publish the port on loopback first. The default NAS mapping binds to the NAS LAN IP. Complete administrator setup before granting other clients access.

For an HTTPS reverse proxy running on the NAS host, apply these settings before first deployment or when converting an existing installation.

1. Choose a hostname such as `sms.example.com`, make it resolve to the NAS for your clients, and obtain a certificate trusted by those clients.
2. Point the proxy's HTTPS frontend to `http://127.0.0.1:8098` for either NAS, or use the host port you configured. On Synology, reverse-proxy rules are under **Control Panel → Login Portal → Advanced → Reverse Proxy**; see [Synology's Advanced settings](https://kb.synology.com/en-global/DSM/help/DSM/AdminCenter/system_login_portal_advanced). A UGREEN deployment needs an HTTPS proxy you have configured separately; no equivalent built-in proxy is assumed here.
3. For a Compose installation, change the application's port mapping and environment as shown below. The example uses host port **8098**. Substitute your configured port if it differs. Keep container port **8000**. For a Task Scheduler installation, set the equivalent `--publish` and `--env` options in the installation task. If you have an existing container, take a final backup, then recreate the container with the same `/data` volume.

```yaml
ports:
  - "127.0.0.1:8098:8000"
environment:
  DATA_DIR: /data
  ALLOWED_HOSTS: "sms.example.com,localhost,127.0.0.1"
  CSRF_TRUSTED_ORIGINS: "https://sms.example.com"
  REQUIRE_HTTPS: "1"
  TRUST_PROXY: "1"
  TRUSTED_PROXY_CIDRS: "REPLACE_WITH_PROXY_PEER_IP/32"
```

4. Replace `REPLACE_WITH_PROXY_PEER_IP/32` with the immediate proxy peer address as seen by the container. Docker may translate a host proxy to a bridge gateway address; do not assume it appears as `127.0.0.1`. Use `/128` for an IPv6 address. List multiple trusted addresses or narrowly scoped networks separated by commas. Do not trust all addresses (`0.0.0.0/0` or `::/0`).
5. Ensure the proxy preserves the requested host, replaces `X-Forwarded-For` with the client address, and sets `X-Forwarded-Proto: https` for HTTPS requests. Apply the changes by redeploying the Compose project or recreating the Task Scheduler container with its existing data volume. Open `https://sms.example.com` and test sign-in and form submission.

This example assumes the proxy runs on the NAS host. A proxy in another container cannot reach the NAS through its own `127.0.0.1`; configure an appropriate private Docker network and restrict direct backend access before enabling proxy trust. Forwarded headers are ignored unless the immediate peer is trusted; `TRUST_PROXY=1` alone does not trust a proxy. A wrong peer address can cause HTTPS redirect loops. Restrict backend access to the proxy and test two different clients so their login limits remain separate. Enabling HTTPS in DSM or UGOS alone does not enable it for UniFi SMS. Router port forwarding is not needed for LAN or VPN access.

## Recover an administrator password

With the container running:

```sh
sudo docker exec -it unifi-sms-app python manage.py changepassword ADMIN_USERNAME
```

Replace `ADMIN_USERNAME` with the existing UniFi SMS username and enter the new password when prompted. Do not delete the database or application secret to reopen first-run setup.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No matching image / unsupported platform | The NAS must support Linux AMD64 or ARM64 and offer a Docker package. No 32-bit ARM image is published. |
| Image download fails | Check NAS DNS, internet access, and outbound HTTPS to the selected registry. Try the other registry by changing only `image:`. GHCR and Docker Hub images are public; no registry credentials are needed. |
| Port already allocated / address already in use | Follow the port-change steps for [Synology](install-synology.md#if-the-port-is-already-in-use), [UGREEN](install-ugreen.md#if-the-port-is-already-in-use), or [Docker Compose](install-docker.md#choose-another-host-port). Recreate the container with the same data volume and use the new host port in the browser URL; keep container port `8000`. |
| Cannot assign requested address | Replace the example IP in the port mapping with an address actually assigned to the NAS. Update it after an address change. |
| Browser cannot connect | Confirm the container is running, the NAS IP and host port are correct, and firewall/routing rules permit the connection. |
| HTTP 400 / DisallowedHost | Add the exact browser hostname or IP to `ALLOWED_HOSTS`, without scheme or port, then redeploy. |
| HTTP 403 / CSRF error | Reload and sign in again. For HTTPS, verify the origin, forwarded protocol header, and proxy settings match the URL you use. |
| Container cannot write `/data` | Use the named volume and no `user:` override. For restored data, verify ownership is `10001:10001`. Do not solve this with permissions `777`. |
| Setup asks for a new administrator after an upgrade | Stop and inspect the `/data` mount. A different or missing volume can make the application look empty. Reattach the original volume. |
| No discovery results | Enter the LTE Pro IP manually. Check device SSH access and NAS-to-device routing. A bridged container may not receive LAN broadcasts. |
| SSH authentication fails | Use the managed device's SSH account, not the NAS or UniFi web account. For keys, confirm the public key was applied to the device. |
| Host key changed | Verify the new fingerprint independently, then use the device wizard to approve the verified replacement. Do not disable host-key checking. |
| Device has no phone number | Some SIM cards do not report one. This does not prevent SMS import. |
| Web container is healthy but no messages arrive | Check importer status in the inbox, the device SSH connection, and whether the SIM actually received a new SMS. |
| SMTP test fails | Verify provider host, port, TLS mode, SMTP credentials, authorized sender, and outbound network access. The test does not save edited settings. |
