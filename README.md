# UniFi SMS

**Read, archive, and send SMS with a UniFi LTE Pro on a NAS or Docker host.**

Search messages in your browser, forward incoming SMS by email or webhook, and connect scripts or MCP clients. [Set up sending](docs/integrations.md#send-a-cellular-sms) to send a text from your browser or an authorized integration.

[![CI](https://github.com/akinfold/unifi-sms/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/akinfold/unifi-sms/actions/workflows/ci.yml)
[![GitHub release](https://img.shields.io/github/v/release/akinfold/unifi-sms?logo=github)](https://github.com/akinfold/unifi-sms/releases/latest)
[![Docker Hub pulls](https://img.shields.io/docker/pulls/akinfold/unifi-sms?logo=docker&logoColor=white)](https://hub.docker.com/r/akinfold/unifi-sms)
[![Platforms: AMD64 and ARM64](https://img.shields.io/badge/platforms-linux%2Famd64%20%7C%20linux%2Farm64-blue?logo=docker&logoColor=white)](https://hub.docker.com/r/akinfold/unifi-sms/tags)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

<a id="install-on-your-nas"></a>

## Install on a NAS or another Docker host

**Before you install**

- Restrict access to the setup page. The first visitor can create the administrator account. Use [HTTPS](docs/nas-maintenance.md#optional-https-access) or an [SSH tunnel](docs/install-docker.md#access-from-another-computer) over a network. The NAS HTTP addresses below are for temporary setup on a trusted, isolated LAN. HTTP exposes passwords, keys, and messages in transit.
- Run one importer per LTE Pro. Once you approve the device, UniFi SMS saves each incoming segment, checks the original again, then **clears its slot on the SIM or modem**. [Back up the entire `/data` volume](docs/nas-maintenance.md#back-up-the-complete-data-volume) to keep your archive.

| Your system | Start here | Open after installation |
| --- | --- | --- |
| **Synology** with Container Manager | [Paste one installation script into DSM Task Scheduler](docs/install-synology.md) | `http://NAS_IP:8098` |
| **UGREEN** with the Docker app | [Paste the Compose configuration into a Docker project](docs/install-ugreen.md) | `http://NAS_IP:8098` |
| **Other Docker hosts** | [Start with Docker Compose](docs/install-docker.md) | `http://localhost:8098` on the host |

The guides use host port **8098**. If it is already in use, follow the port-change steps for [Synology](docs/install-synology.md#if-the-port-is-already-in-use), [UGREEN](docs/install-ugreen.md#if-the-port-is-already-in-use), or [Docker Compose](docs/install-docker.md#choose-another-host-port). Use your chosen port in the browser URL; keep container port **8000**.

Both NAS guides finish in your browser: **install → create an administrator → connect the LTE Pro → receive a test SMS**. No NAS SSH, source checkout, external database, registry account, or `.env` file is needed for NAS installation.

You need a NAS or another Docker host that supports **Linux AMD64 or ARM64 containers**, the LTE Pro's IP address, and its **device SSH credentials** or access to UniFi Network to add a key. The host must be able to reach the device over SSH. The NAS guides list supported models and software versions. The images require a 64-bit platform.

## What you get

- **See messages sent to your SIM.** Read notifications from your mobile carrier and SMS from other senders in one searchable inbox.
- **[Send a cellular SMS](docs/integrations.md#send-a-cellular-sms).** Set up sending in the browser. Your carrier may charge for test messages and outgoing SMS. The modem can confirm submission without confirming delivery to the recipient.
- **Receive SMS in your email inbox.** Forward new messages through your SMTP server, with a test-email button, automatic retries, and delivery status for each SMS.
- **Use the REST API from scripts.** Search, read, create, update, and delete archive records with a dedicated access key.
- **Connect an MCP client.** Give a compatible client access to the archive through Streamable HTTP and a separate Bearer key.
- **Trigger workflows with webhooks.** Send new, complete incoming messages as JSON events to your application or automation service, with an optional secret header, retries, and visible delivery status.
- **Monitor your SIM balance.** Verify a carrier balance request, check it on a schedule, and receive low-balance alerts by email or SMS. See [SIM balance setup](docs/behavior.md#sim-balance).
- **Track LTE statistics.** View download and upload volumes, the transfer rates your connection carried, and signal quality. Browse daily and monthly traffic totals for a selected date range. See [LTE statistics](docs/behavior.md#lte-statistics).
- **Recover an unresponsive modem.** Enable [automatic recovery](docs/behavior.md#automatic-device-recovery) on a trusted `U-LTE-Pro-EU` device with SMTP configured. Receive email reports about failed checks, restarts, and recovery. This feature is off by default. Each restart interrupts LTE service.
- **Trace a request.** Open [Logs](docs/behavior.md#service-logs) to follow activity, filter by request ID, or download the retained logs as a ZIP file.
- **See one copy of each message.** Identical copies in the SIM and modem memory appear once in the inbox.

One container runs the web app and importer; one persistent volume holds the archive and settings. The importer checks for messages about once a minute. Messages it cannot safely decode, save, or verify remain on the device with a warning. See [SMS import and deletion](docs/behavior.md#sms-import-and-deletion) for details.

![UniFi SMS inbox showing an archived message, a cleared device slot, and email and webhook delivery statuses](docs/images/inbox-demo.png)

*Example inbox using synthetic device details, messages, and statuses.*

## Verify your first SMS

After you approve the LTE Pro in the connection wizard, the worker starts importing SMS and clearing archived copies from both the SIM and modem memory. Send a test SMS to the SIM, wait for the next scan, and open it in the inbox. **Saved in your archive. Device slot cleared.** confirms both steps for that message.

Need help with SSH credentials or the device fingerprint? Follow [First launch](docs/nas-first-run.md). Entering the LTE Pro's IP directly is the shortest route; local network search is optional.

## Forward new SMS to email

1. Open **Settings → Email forwarding** and enter your SMTP server, sender, and recipients.
2. Select **Send test email** and check the recipient inbox. The test uses the form values without saving them.
3. Select **Enable email forwarding**, then **Save settings**.
4. Send a **new SMS from another phone** to the SIM. Check that it arrives by email and shows **Email sent** in UniFi SMS.

Email and webhooks queue messages that become complete while forwarding is enabled. The archive keeps recognized balance replies and the sending wizard's test messages without forwarding them. Enabling forwarding leaves older complete messages alone. Failed deliveries retry automatically without blocking archiving. **Email sent** means the SMTP server accepted the message. Check the destination inbox for delivery. See [email setup](docs/nas-first-run.md#step-7-set-up-optional-forwarding-and-integrations) and [delivery behavior](docs/behavior.md#email-delivery).

## Connect scripts, MCP clients, and webhooks

All integrations are optional, disabled by default, and configured in the browser.

| Connect with | Use it for | Setup and first check |
| --- | --- | --- |
| **REST API** | Manage the archive and optionally send SMS | [Enable a key and find your test SMS](docs/integrations.md#use-the-rest-api) |
| **MCP** | Manage the archive and optionally send SMS from a compatible client | [Connect with the official Python SDK](docs/integrations.md#connect-an-mcp-client) |
| **Webhooks** | Forward new SMS as JSON events to your workflows | [Configure a receiver and verify delivery](docs/integrations.md#forward-new-sms-to-a-webhook) |

REST and MCP keys each grant read and write access to the whole archive. There is no read-only key. Creating archive records never sends a cellular SMS or triggers forwarding. [Cellular sending](docs/integrations.md#send-a-cellular-sms) requires a separate permission for each integration. Both permissions are off by default.

MCP clients need Streamable HTTP and a custom Bearer header. Webhooks are outgoing HTTP notifications. Use HTTPS for API or MCP access over a network.

## Keep your archive

**Back up the complete data volume:** imported SMS are removed from the LTE Pro. Protect backups as secrets. They include messages, accounts, settings, and usually the encryption key. If you supply `DJANGO_SECRET_KEY` separately, keep that value in your secret store. Replacing the container preserves the archive when you keep its volume. Deleting the volume deletes the archive.

Follow [backup, restore, and upgrade instructions](docs/nas-maintenance.md), including a Synology backup task that requires no NAS SSH. For migration, use the [final backup mode](docs/nas-maintenance.md#back-up-the-complete-data-volume) to leave the old importer stopped. `latest` tracks the latest stable release. Redeploy the container to update it.

## Documentation and support

- [First launch: administrator, device credentials, and test SMS](docs/nas-first-run.md)
- [Backups, upgrades, migration, HTTPS, and password recovery](docs/nas-maintenance.md)
- [Import, device cleanup, and delivery behavior](docs/behavior.md)
- [REST API, MCP, and webhook reference](docs/integrations.md)
- [Docker host access and troubleshooting](docs/install-docker.md#troubleshooting)
- [Source builds and development](docs/development.md)
- [Release validation](docs/releases.md) and [release notes](https://github.com/akinfold/unifi-sms/releases)
- [Report a bug or suggest a feature](https://github.com/akinfold/unifi-sms/issues)

Contributions are welcome — see [Contributing](CONTRIBUTING.md). Report vulnerabilities privately using the [Security policy](SECURITY.md).

Released under the [MIT License](LICENSE). UniFi SMS is an independent project, not affiliated with or endorsed by Ubiquiti.
