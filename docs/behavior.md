# UniFi SMS behavior and limits

Use the [installation guides](../README.md#install-on-your-nas) to install the application. This reference describes discovery, saved credentials, and message processing.

## Device discovery

Search combines UniFi discovery on UDP port `10001` with unauthenticated SSH banner checks on TCP port `22`. Reverse DNS (PTR) adds hostnames and places names matching LTE Pro first. **Likely LTE Pro** means the hostname suggests the model; a DNS name does not establish device identity. The authenticated connection check confirms the LTE model before trust or import.

Search can take just over a minute. The interface shows a countdown and lists the subnets it checked. The search limits concurrent SSH connections and waits for delayed connection and banner responses. Candidates still appear without hostnames if DNS is unavailable or slow.

Docker bridge networking does not expose the host LAN directly. Automatic search also tries four common subnets: `192.168.0.0/24`, `192.168.1.0/24`, `10.0.0.0/24`, and `10.0.1.0/24`. For another network, enter its private IPv4 subnet under **LAN subnet**, with at most 256 addresses. Enter the address manually if SSH uses another port or the network blocks discovery.

## Credentials and device trust

Only an explicitly trusted configuration is used for import. The application writes the approved host key to `/data/known_hosts` with owner-only permissions and checks it on later connections. A changed or missing key stops connections.

The app encrypts device passwords, private keys, SMTP passwords, and webhook secrets before saving them in SQLite. It leaves SMS text readable in the database. By default, `/data/secret-key` holds the application secret. Protect and encrypt the entire backup separately. Older backups can contain plaintext SMTP passwords. If you supply `DJANGO_SECRET_KEY` externally, restore that same value before startup. A volume backup alone may omit it. See [backup and recovery](nas-maintenance.md#back-up-the-complete-data-volume).

A connection check expires after ten minutes. Changing credentials requires another check. The active connection stays in use until a replacement is checked and trusted. Canceling the wizard discards its draft; drafts expire after 24 hours.

Device and SMTP configuration comes from the web interface. Legacy `LTE_*` and `SMTP_*` environment variables are ignored. The worker uses a fixed serial device and scans both SMS storage areas automatically.

## Device information

The inbox shows the configured SSH address, the hardware model read from `board.name` in `/etc/board.info`, the phone number stored on the SIM, and the time of the last successful SIM check. Device details are visible only to signed-in administrators. The worker reads the subscriber number through QMI after administrator setup and every hour after that. If the modem cannot supply a number through QMI, the worker tries AT+CNUM. It saves the result in SQLite. Some SIM cards do not store a number. The inbox shows **Not available** when the device returns none.

Select **Update from device** to refresh the model and SIM number, for example after replacing the SIM. The button shows **Updating…** until the worker finishes. A request waits if the worker is importing messages or forwarding email. Number checks use the same modem lock as SMS imports.

If a check fails, the inbox keeps the last saved number and labels it as outdated. Each time you open the inbox with a number or model error, it requests one fresh check or follows the check already in progress. The page updates as soon as the worker returns the result. A balance update has its own schedule and cannot clear a device error.

A successful empty response clears the previous number. Changing the configured device address or SSH port uses a separate cached result. Reading the number does not change the number stored on the SIM. Model checks run independently of SIM number checks. If the model cannot be read, the inbox keeps its saved value and shows that the update failed.

## QMI connection retries

The worker uploads a bridge to the device over SSH. Once the bridge connects to `qmi-proxy`, it writes `QMI1 READY` followed by a newline to standard output. The upload and the wait for this confirmation share a 35-second deadline. If the confirmation is missing, incomplete or invalid, the worker closes the channel without sending a QMI request. It can still use AT.

After the worker receives the full confirmation, it starts the response timer and sends CTL Open (`0xFF00`). If this request times out without receiving a single byte, the worker closes that channel and tries once more before falling back to AT. The retry starts a new bridge and opens a new socket to `qmi-proxy` on a fresh channel of the same SSH connection. The worker keeps the device lock throughout both attempts.

Each attempt has its own response timeout. Two silent attempts take about 30 seconds in addition to bridge startup. A partial reply, an explicit rejection or a closed channel ends the attempt without a retry. The worker reuses a working session. This retry never repeats an SMS submission, deletion, USSD request or other service command. A timeout while opening QMI cannot count toward an automatic reboot.

## Automatic device recovery

Automatic recovery is off by default. To enable it, first trust the device in **Settings → Device** and configure an SMTP server and sender in **Settings → Email forwarding**. Open **Settings → Recovery**, enter a report address, select **Enable automatic reboot over SSH**, and save. This setting applies only to the trusted connection. If the connection changes, review the new device before enabling recovery again.

**A reboot interrupts LTE connectivity.** If the hourly check times out or loses the connection, the worker starts checking both interfaces. It checks the operating mode through QMI first and asks for the message mode through AT if QMI fails. The worker waits one modem response timeout (15 seconds) between consecutive checks. A busy importer can delay a check. Opening the inbox or selecting **Update from device** cannot increase the failure count. A successful manual check ends recovery.

A check counts toward a reboot only when both requests time out without a reply. A failed login, an unavailable QMI bridge, a busy modem lock, a partial response or an explicit modem error cannot authorize a reboot. After three consecutive dual timeouts, the worker reconnects over SSH and checks both interfaces once more. It runs `/sbin/reboot` only if both still time out, the SSH host key is trusted, the board is `U-LTE-Pro-EU` and the Linux boot ID still matches.

The worker checks status two minutes after a restart attempt. A changed boot ID confirms a restart. A valid status response over either interface confirms recovery. The email report includes a UTC timeline and distinguishes these results. If the modem still does not respond, the worker reports the failure and checks again five minutes after the attempt. Every further restart requires another check of both interfaces and the same safety checks. The cycle ends when the device responds or you turn recovery off.

The worker sends a recovery report when the device responds. If SMTP fails, reports remain in the database. Delivery retries start after one minute and back off to one hour. **Settings → Recovery** shows how many reports still await delivery. After a process interruption, a retry can deliver the same report twice with the same Message-ID.

## Service logs

Administrators can open **Logs** to follow new events. Select a log, expand a row to inspect the event, or filter the loaded rows by text or request ID. The viewer checks for new rows every two seconds while visible. **Load older events** pauses live updates. **Resume** returns to the live view. The viewer holds up to 500 rows and hides its own read requests by default.

**Download all logs (.zip)** includes three files, each with one JSON object per line, including retained rotations.

| File | Contents |
| --- | --- |
| `access.log` | HTTP requests, including REST and MCP, management commands, and background operations |
| `requests.log` | Outgoing commands and requests to the device, discovery services, SMTP servers, and webhooks |
| `error.log` | Failed requests, integration errors, worker failures, and application diagnostics |

Each event has an ISO 8601 UTC timestamp, an event ID, and a request ID. Use the `X-Request-ID` response header to trace a request across the logs. The service generates this ID and passes it to queued work. Scheduled jobs get their own IDs.

Logs include routes, methods, status codes, timings, and parameters. The service omits credentials and uses HMAC-SHA-256 fingerprints for sensitive values such as phone numbers, message text, addresses, and unrecognized fields. It fingerprints raw diagnostic messages and records exception types and stack locations. The local fingerprint key stays out of the download. Treat downloaded logs as private operational data.

To bound resource use, the service inspects up to 128 KiB of a request body read by the application, limits nested fields and lists, and shortens oversized records to a summary. Each log rotates at 1 MiB under `DATA_DIR/logs`. Entries expire after seven days. If a log reaches 64 MiB first, the service removes its oldest segments. The service also writes the same protected events to standard error, which Docker captures. Standard output remains available for command results. The supplied Docker configurations limit Docker's separate JSON logs to seven files of 10 MB each. Existing installations retain their own Docker logging settings until you recreate the container with the updated configuration.

### Trace a QMI connection

Filter `requests.log` by request ID and group events by `attempt` (1 or 2). A successful `ssh.qmi.start` means the SSH client sent the helper. A successful `qmi.ready` means the client received the full confirmation from the bridge. If `qmi.ready` fails, check the bridge phases before investigating modem response times. Look for `qmi.connect` for the outcome of the whole connection attempt and `qmi.retry` for the decision to retry.

Each `qmi.bridge` event identifies one phase. The helper reports `start`, `connected` to the proxy, `request_received` from SSH, `request_forwarded` to the proxy and `response_received` from the proxy. The service records each phase once. It collects available events after opening the session and during cleanup. Use `elapsed_ms` for the time since the helper started and `bytes` for the size of the first chunk at that phase.

For example, if attempt 1 ends at `request_forwarded` and `qmi.request` times out, the bridge wrote to the proxy socket and reported no reply. This alone cannot establish whether the modem received the request. If attempt 2 reaches `response_received`, check `qmi.connect` to confirm that the reply opened the session.

Connection and I/O failures also appear in `error.log` with a phase such as `connect_failed` or `proxy_write_failed`. The service accepts only known phase names and numeric measurements. It discards raw stderr and QMI payloads. The phase `unobserved` means the service received no valid bridge diagnostics.

## LTE statistics

Open **LTE statistics** to view mobile data, transfer rates, and signal quality for the last 24 hours, 7 days, or 30 days. During SMS polling, the worker samples the modem up to once a minute. Transfer rates show observed traffic and do not run a speed test. Select RSRP, RSRQ, or SINR to see how reception, signal quality, or interference changed. Hover over the chart or focus it and use the arrow keys to inspect an interval.

The worker reads RSRP, RSRQ, and SINR from the QMI Network Access Service (NAS). It uses AT if the QMI read fails. For traffic, it checks that the data connection is active before and after reading the current session’s received and transmitted byte counts from the QMI Wireless Data Service (WDS). If those counters are unavailable, it tries the device’s network interface counters over SSH.

When the counter source changes or a WDS counter decreases, the worker takes a new baseline. It also starts a new interval after a missing WDS reading or a gap longer than five minutes. These intervals contribute no traffic estimate. A reconnect between successful polls can go undetected if the new counters already exceed the previous values.

In **Traffic history**, select an inclusive UTC date range and group the data by day or month. The download and upload totals include measured intervals within the selected dates. Missing measurements appear as gaps. History starts when the worker collects its first valid counter interval.

The application keeps recent samples for 30 days and daily totals for up to 10 calendar years. Upgrading preserves the SMS archive and starts collecting new statistics. No prior traffic records are estimated.

## SIM balance

The worker prefers QMI for SIM identity, carrier details and USSD. If QMI cannot prepare a USSD request, the worker tries AT before submission. After submission, it never repeats the request through another interface. SMS requests use the verified sending profile when available.

Open **SIM balance → Set up monitoring** and confirm your carrier and plan. A network prefix from the SIM can suggest an operator. For an unlisted plan, choose **Set up manually** and enter the balance request published by your carrier. You can test direct USSD, an SMS request, or a service code that returns a balance by SMS. For the SMS methods, enter the reply sender exactly as it appears in received messages. Availability depends on the plan, network, and modem. Carrier request charges may apply.

The wizard tries one request at a time. SMS tests show the remaining wait time. If the app cannot identify an amount, manual setup lets you specify the currency and the text that precedes it. After the wizard verifies a result, choose a schedule and select **Enable monitoring**. The default interval is six hours for direct USSD and 24 hours for requests with an SMS reply.

When monitoring is enabled, the inbox shows a separate **SIM balance** card with the last confirmed amount and the time of the balance check. Select the card to open the balance page. A failed check leaves this value visible and marks it as outdated. Use **Check now** for an on-demand update or **Change profile** to verify another request. A check against a different SIM suspends monitoring until setup is completed again. Recognized carrier SMS stay in the archive without entering ordinary email and webhook forwarding queues.

Set a threshold and one or both alert channels under **Edit schedule and alerts**. Email uses the saved SMTP server. SMS alerts require a verified Send SMS profile for the same SIM. Each channel attempts one notification when a confirmed balance reaches or falls below the threshold, and can notify again after the balance recovers and drops back. The balance page shows the outcome for each channel.

## Email delivery

Configure forwarding under **Settings → Email forwarding**. **Replace password** enters a new password; **Remove login details** clears both username and password when saved. Leave both credentials empty only for a server that accepts mail without authentication.

**Send test email** uses the current form without saving it and works while forwarding is disabled. A blank password uses the saved password. The test sends a separate message to every configured recipient. A successful test means the server accepted it; check the recipient inbox and spam folder for delivery.

Only messages completed while forwarding is enabled enter the persistent queue. Recognized replies to balance checks and recognized test messages from the sending wizard stay in the archive without entering the email or webhook queue. To test delivery, send a new, ordinary SMS from another phone after enabling forwarding. Existing complete messages are not sent retroactively. Multipart SMS wait until all parts arrive. Each email includes the SMS sender, received timestamp with its UTC offset, and full text. Recipients receive separate copies.

When forwarding is configured and enabled, the inbox and message reader show **Email pending**, **Email error**, or **Email sent**. Sent messages include the sending time. **Email not queued** means the SMS has no forwarding job, for example because it was imported before forwarding was enabled. Statuses are hidden while forwarding is disabled or its settings are incomplete.

SMTP delivery runs after modem import. Delivery failures leave the SMS archive and device cleanup unaffected. Retries start after one minute and back off to one hour; the worker checks once a minute. Disabling forwarding pauses queued messages. Pending messages use current server and authentication settings, while recipient addresses are fixed when the first delivery attempt starts. Deleting an archived SMS also cancels its queued delivery unless a send is already in progress.

Successful recipients are recorded separately, so a retry after a partial failure does not resend to them. SMTP cannot guarantee exactly-once delivery: a crash after server acceptance but before recording success may cause a duplicate. Retries retain the same Message-ID for each recipient. The Settings page shows pending delivery counts and the latest failure. A successful send means the SMTP server accepted the message, not that it reached the recipient's inbox.

## SMS import and deletion

Each scan reads received SMS from the SIM (`SM`) and then from the modem’s internal memory (`ME`) under the same device lock. The worker asks QMI WMS, the modem’s messaging service, for read and unread messages in each store. Sent messages and drafts stay on the device.

If QMI is unavailable or rejects a request before the worker gets a usable list for a store, the worker can scan that store through AT. A malformed QMI listing stops that store’s scan. The worker verifies and deletes each copy through the same interface and in the same store that reported it. Slot numbers can overlap across stores and differ between QMI and AT.

Text decoding covers GSM-7, its standard extension alphabet, UCS-2, numeric and alphanumeric senders, and multipart headers with 8-bit or 16-bit references.

Each segment is committed to SQLite with its original PDU before any deletion. The importer rereads the slot, compares the complete PDU and requests deletion of that slot alone. If the modem does not confirm deletion, the worker waits for the next scan to check what remains. SQLite uses WAL and synchronous `FULL`. A local file lock and a device-side lock prevent concurrent instances of this importer from sharing the same modem.

If reading, decoding, verification, or saving fails, the affected slot is retained. A deletion failure leaves the archive intact and is retried on the next scan. A scan also reconciles archived segments that have already disappeared from the device. Unsupported binary messages, compressed messages, language-shift headers, and malformed PDUs remain on the device and produce a warning in the inbox.

Multipart segments are grouped by device, sender, reference, part count, and a 24-hour timestamp window. Missing parts are shown explicitly. Reference reuse within that window can be ambiguous; original PDUs are retained with the archive. Parts can arrive in either store. If several incomplete messages match a part, the worker leaves that part on the device. Identical PDUs share one archived message and one set of forwarding jobs. Each store has its own cleanup receipt, even when both copies use the same slot number.

Deleting messages in the web interface removes their archive content. This action is blocked while any segment still awaits confirmed device cleanup. Minimal fingerprint receipts remain to prevent deleted messages from reappearing after a replay; they contain no message text after deletion. SQLite deletion is not forensic erasure of database pages or backups.

Only one service instance should own the database volume. Avoid running another SMS reader or deletion tool against the modem at the same time: external tools and firmware do not honor the service's lock. The modem checks and deletes a slot in separate operations. QMI scans leave the serial port untouched. An AT scan restores the original text/PDU mode and serial settings when the session closes. The last storage selected for AT reads and deletions remains selected after the scan.

## Health and recovery

The inbox shows importer state, pending device cleanup, and the last successful scan. A stopped importer becomes stale in the interface. `/healthz/` checks the web process and SQLite connectivity; modem failures appear in the inbox without making the HTTP service unhealthy. The container exits if either its web server or importer exits, allowing the restart policy to recover it.

A lost SSH session normally releases the device lock. After a device crash, `/tmp/unifi-sms-modem.lock` may need removal through a trusted administrative console. First confirm that no importer session is active. The importer does not remove another session's lock automatically.
