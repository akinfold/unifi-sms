# Build and develop UniFi SMS

For deployment from the published image, use the [installation guides](../README.md#install-on-your-nas). The procedures below require a source checkout. Repository access is separate from anonymous access to the public image.

## Build from source with Docker Compose

Use a separate Docker host for development if you already run UniFi SMS. The source and registry configurations share project `unifi-sms`, container `unifi-sms-app`, and volume `unifi-sms_sms-data`. Starting a source build there can replace your installation and migrate its archive. Check for existing resources first. The [registry installation guide](install-docker.md#1-start-the-container) lists the names to check. Skip its download and startup steps for a source build.

The source file builds `unifi-sms:dev` locally and binds port `8098` to loopback. The explicit `-f compose.yaml` excludes local overrides. Include any intended override file explicitly. Run the following commands from the repository root.

```sh
if [ ! -f .env ]; then cp .env.example .env; fi &&
docker compose -f compose.yaml up --build -d &&
docker compose -f compose.yaml ps
```

Open [http://localhost:8098](http://localhost:8098) and create the administrator. Before approving a real device, [review how imports clear device slots](behavior.md#sms-import-and-deletion) and stop any other importer for the same device.

If host port **8098** is in use, edit `.env` in the repository root and set `PORT=18098`, or choose another free host port. Keep the other settings and container port **8000** unchanged. Apply the change with `docker compose -f compose.yaml up --build -d`, then open `http://localhost:18098` using your chosen port. This recreates the container while keeping its data volume; restarting it alone does not apply a new port mapping. For an existing installation, retain its current `PORT` value unless you intend to change it.

## Run locally with Python

### Start the web interface

Use Python **3.14** and the pinned dependencies in `requirements.txt`. From the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py bootstrap
.venv/bin/python manage.py runserver --insecure
```

For browser-only development, leave the worker stopped and skip device setup. Device checks and test sends in the web interface can still contact real services.

Open [http://localhost:8000](http://localhost:8000). `--insecure` serves the collected local assets through Django's development server. Use the Docker image for deployment.

If port **8000** is busy, choose a free port in the `runserver` command:

```sh
.venv/bin/python manage.py runserver 127.0.0.1:18098 --insecure
```

Then open `http://localhost:18098`, using your chosen port. The `PORT` setting in `.env` applies only to the Docker host port. Both `runserver` and the worker ignore it.

The local application stores its database and persistent secret in the ignored `data/` directory unless `DATA_DIR` is set.

### Build the QMI bridge

For a source installation with a device, install Go 1.26 (the version used in the [Dockerfile](../Dockerfile)). From the repository root, build the small program that communicates with the modem over QMI.

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath \
  -ldflags='-s -w' -o modem/qmi_bridge/qmi-bridge-mips modem/qmi_bridge/main.go
```

The output is an ignored Linux MIPS executable for the modem. AMD64 and ARM64 refer to Docker hosts. The Docker image already includes the bridge. Rebuild the executable when updating the worker from source.

QMI is the primary interface. If the bridge is missing, imports can use AT commands over the serial interface on supported devices. Automatic recovery requires timeouts on both interfaces, so it cannot reboot the device in this case. [Outgoing SMS](integrations.md#send-a-cellular-sms) use the verified sending profile and never switch interfaces to retry a send.

### Start the worker

[Build the QMI bridge](#build-the-qmi-bridge) first. Use a test device and stop any other importer for it. The worker starts importing and clearing archived device slots as soon as the connection is active. It also processes queued sends and deliveries. Start the worker in a second terminal with the same working directory and environment.

```sh
.venv/bin/python manage.py runworker
```

[Verify the device](nas-first-run.md#step-5-verify-and-approve-the-device) in the browser and check the next scan in the inbox.

## Validate changes

Use the Python environment above, Node.js 22, a POSIX shell, and Docker. Run these checks from the repository root.

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m ruff check .
.venv/bin/python -m pip_audit --disable-pip --no-deps -r requirements.txt
.venv/bin/python scripts/check_docs.py
.venv/bin/python manage.py test inbox modem --noinput
.venv/bin/python -m unittest discover -s scripts -p 'test_*.py'
.venv/bin/python manage.py makemigrations --check --dry-run
node --test tests/*.test.cjs
docker build -t unifi-sms:ci .
.venv/bin/python scripts/smoke_install.py --image unifi-sms:ci
.venv/bin/python scripts/smoke_sms.py --image unifi-sms:ci --qmi
.venv/bin/python scripts/smoke_sms.py --image unifi-sms:ci
```

The documentation check validates local links and headings, example syntax, and NAS Compose snippets. When navigation or status labels change, compare the [README screenshot](images/inbox-demo.png) with the running interface and update it using synthetic data only.

The two [SMS cycle tests](releases.md#sms-cycle-gate) use a simulated device and SMTP server. The first exercises QMI and the second exercises AT commands. They do not establish compatibility with physical hardware.

The installation smoke test requires a running local Docker daemon. It uses a temporary container, a new named volume, and a loopback port assigned by Docker. It creates a disposable administrator through the HTTP setup form and verifies login and persistence after a restart. It removes its test resources on success or failure and leaves existing installations unchanged. CI runs this check before release publication.

### Test an upgrade

Build `unifi-sms:ci` as above. For a release tag, select the highest published stable version below the target. For a branch or pull request, select the highest published stable version. Exclude drafts and prereleases. The example uses `v0.5.1` for a `v0.5.2` candidate. Fetch the corresponding Git tag from the trusted upstream first.

```sh
.venv/bin/python -m pip install -r scripts/requirements-integrations.txt
.venv/bin/python -m playwright install --with-deps chromium
(
  set -eu
  tag=v0.5.1
  previous="ghcr.io/akinfold/unifi-sms:${tag#v}"
  expected=$(git rev-parse --verify "refs/tags/$tag^{commit}")
  docker pull "$previous"
  revision=$(docker image inspect "$previous" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')
  if [ "$revision" != "$expected" ]; then
    echo "The image revision does not match $tag." >&2
    exit 1
  fi
  digest=$(docker image inspect "$previous" --format '{{index .RepoDigests 0}}')
  .venv/bin/python scripts/smoke_upgrade.py --previous-image "$digest" --image unifi-sms:ci
)
```

The upgrade test creates synthetic data with the previous image, stops it, and starts the candidate with the same temporary volume. It checks administrator login, sessions, SMS, device and SMTP settings, encrypted credentials, and host trust. Using the preserved settings and keys, it then verifies SSH import, committed storage before slot cleanup, authenticated email delivery, REST and MCP CRUD, webhook delivery, retries, and status visibility in Chromium. It compares the original records again after the cycle. Both images must support REST API, MCP, and webhooks. It removes both containers and the volume after the run; pass `--artifacts-dir PATH` to save failure diagnostics. CI selects and verifies the previous release automatically; see the [upgrade gate](releases.md#upgrade-gate).

## Validate integrations in the container

Build the candidate image with `docker build -t unifi-sms:ci .`, then install the host-side test dependencies and Chromium:

```sh
.venv/bin/python -m pip install -r scripts/requirements-integrations.txt
.venv/bin/python -m playwright install --with-deps chromium
.venv/bin/python scripts/smoke_integrations.py --image unifi-sms:ci
```

The check uses disposable Docker resources, synthetic SMS, a test administrator, the official MCP SDK, Chromium, and a local webhook receiver. It verifies API authentication and CRUD, webhook delivery and retries, and status visibility. Existing containers and their data are not used. Pass `--artifacts-dir PATH` to save failure diagnostics. CI runs the same [integration gate](releases.md#integration-gate) before publication to either registry.

## Test coverage

Tests use synthetic messages and a simulated modem. They cover PDU decoding, saving before deletion, slot reuse, recovery, multipart assembly, administrator setup, authentication and CSRF, trusted connection setup, device and SMTP credential encryption, encryption migration without data loss, SMTP settings, and forwarding retries. They also cover REST and MCP authentication and archive CRUD, webhook settings and retries, delivery status rendering, and hiding disabled integrations. Security regressions also cover bounded API authentication work, proxy-header spoofing, isolated login limits, malformed REST and MCP JSON, and total SSH and webhook deadlines. Legacy device and SMTP environment variables are ignored rather than overriding saved settings.

Since `0.1.1`, UniFi SMS verifies the host key before sending SSH credentials. See [requirements.txt](../requirements.txt) for the current Paramiko version and the [security policy](../SECURITY.md#supported-versions) for legacy SSH compatibility.

A Linux-only test exercises the device-side shell through a virtual serial port, including mode restoration and lock cleanup. Verify compatibility with the target LTE Pro firmware before relying on unattended import; simulated tests do not establish hardware compatibility.

PDU fields follow [3GPP TS 23.040](https://www.etsi.org/deliver/etsi_ts/123000_123099/123040/16.00.00_60/ts_123040v160000p.pdf). UniFi SMS connects over SSH and uses QMI or serial AT commands to access the modem. It does not need the controller HTTP API.
