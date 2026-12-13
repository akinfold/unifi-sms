"use strict";
const byId = (id) => document.getElementById(id);
const token = document.querySelector("#csrf input").value;
let firstStatus = true, requestingPhone = false;
let phoneBusy = false, importState = "", statusTimer, statusRequestNumber = 0;
let page = 1, pages = 1, selected = new Set(), opened = null, requestNumber = 0, detailRequestNumber = 0;
const date = uiDates.dateTime;
const node = (tag, className, text) => { const item = document.createElement(tag); item.className = className; if (text !== undefined) item.textContent = text; return item; };
function showError(error) { byId("alert").textContent = error.message; byId("alert").hidden = false; }
async function api(url, data) {
  const response = await fetch(url, {method: data === undefined ? "GET" : "POST", headers: {"X-CSRFToken": token, "Content-Type": "application/json"}, body: data === undefined ? undefined : JSON.stringify(data), credentials: "same-origin"});
  if (response.status === 403) { location.assign("/login/"); throw new Error("Please sign in again."); }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "The request failed. Please try again.");
  return result;
}
function forwardingStatus(message, enabled) {
  if (!enabled) return document.createDocumentFragment();
  const states = {
    sent: ["Email sent", "The SMTP server accepted this message for all recipients."],
    pending: ["Email pending", "Waiting for the next delivery attempt."],
    error: ["Email error", "The last delivery attempt failed. Automatic retries are scheduled."],
    not_queued: ["Email not queued", "This SMS has no email forwarding job. Only new, complete messages imported while forwarding is enabled are queued."]
  };
  const forwarding = message.forwarding || {};
  const state = Object.hasOwn(states, forwarding.state) ? forwarding.state : "not_queued";
  const [label, description] = states[state];
  const status = node("div", "forwarding-status");
  const badge = node("span", `forwarding-label forwarding-${state}`, label);
  badge.title = description;
  status.append(badge);
  if (state === "sent" && forwarding.sent_at) {
    const sentAt = node("time", "forwarded-at", `Sent ${date(forwarding.sent_at)}`);
    sentAt.dateTime = forwarding.sent_at;
    sentAt.title = date(forwarding.sent_at);
    status.append(sentAt);
  }
  return status;
}
function webhookStatus(message, enabled) {
  if (!enabled) return document.createDocumentFragment();
  const states = {
    sent: ["Webhook sent", "The webhook endpoint accepted this message with a 2xx response. This does not confirm downstream processing."],
    pending: ["Webhook pending", "Waiting for the next delivery attempt."],
    error: ["Webhook error", "The last delivery attempt failed. Automatic retries are scheduled."],
    not_queued: ["Webhook not queued", "This SMS has no webhook delivery job. Only new, complete messages received while the webhook is enabled are queued."]
  };
  const webhook = message.webhook || {};
  const state = Object.hasOwn(states, webhook.state) ? webhook.state : "not_queued";
  const [label, description] = states[state];
  const status = node("div", "webhook-status");
  const badge = node("span", `webhook-label webhook-${state}`, label);
  badge.title = description;
  status.append(badge);
  if (state === "sent" && webhook.sent_at) {
    const sentAt = node("time", "webhook-sent-at", `Sent ${date(webhook.sent_at)}`);
    sentAt.dateTime = webhook.sent_at;
    sentAt.title = date(webhook.sent_at);
    status.append(sentAt);
  }
  return status;
}
function selection() {
  byId("selection-count").textContent = selected.size ? `${selected.size} selected` : "Select messages";
  byId("delete").disabled = !selected.size;
  const boxes = [...document.querySelectorAll(".message-checkbox")];
  byId("select-all").checked = boxes.length > 0 && boxes.every((box) => box.checked);
  byId("select-all").indeterminate = boxes.some((box) => box.checked) && !byId("select-all").checked;
}
function importInProgress() {
  return importState === "queued" || importState === "syncing";
}
function emptyInboxText() {
  if (byId("search").value || byId("unread").checked) return "No messages match your filters.";
  if (importInProgress()) return "Messages will appear here as they are imported.";
  return ({
    "": "Loading your inbox…",
    waiting: "Connect a device in Settings to import messages.",
    warning: "Some messages could not be imported. Check the import status above.",
    error: "Check the connection status above to resume importing.",
    stale: "Messages will appear when the importer is running again."
  })[importState] || "No messages yet. New messages will appear here automatically.";
}
function canRefreshInbox() {
  return !selected.size && !byId("delete-dialog").open;
}
async function load() {
  const sequence = ++requestNumber;
  try {
    const requestedOpened = opened;
    const query = new URLSearchParams({page, q: byId("search").value, unread: byId("unread").checked ? "1" : "0"});
    if (requestedOpened !== null) query.set("opened", requestedOpened);
    const data = await api(`/api/messages/?${query}`);
    if (sequence !== requestNumber || requestedOpened !== opened) return;
    page = data.page; pages = data.pages; selected.clear();
    byId("count").textContent = data.count;
    byId("list").replaceChildren();
    if (!data.forwarding_enabled && byId("reader-forwarding")) byId("reader-forwarding").replaceChildren();
    if (!data.webhook_enabled && byId("reader-webhook")) byId("reader-webhook").replaceChildren();
    if (!data.messages.length) {
      const empty = node("div", "empty", emptyInboxText());
      empty.id = "empty-inbox";
      byId("list").append(empty);
    }
    for (const message of data.messages) {
      const row = node("div", `message-row ${message.read ? "" : "unread"} ${opened === message.id ? "active" : ""}`);
      const checkbox = node("input", "message-checkbox"); checkbox.type = "checkbox"; checkbox.setAttribute("aria-label", `Select message from ${message.sender}`);
      checkbox.addEventListener("change", () => { if (checkbox.checked) selected.add(message.id); else selected.delete(message.id); selection(); });
      const button = node("button", "message-open"); button.type = "button";
      const top = node("div", "message-meta"); top.append(node("strong", "sender", message.sender));
      const receivedAt = node("time", "received-at", `Received ${date(message.received_at)}`);
      receivedAt.dateTime = message.received_at;
      button.append(top, receivedAt, node("p", "preview", message.text));
      if (message.total_parts > 1 || message.pending_cleanup) button.append(node("span", "badge", message.pending_cleanup ? "Awaiting device cleanup" : `${message.saved_parts}/${message.total_parts} parts saved`));
      button.append(forwardingStatus(message, data.forwarding_enabled));
      button.append(webhookStatus(message, data.webhook_enabled));
      button.addEventListener("click", () => openMessage(message.id));
      row.append(checkbox, button); byId("list").append(row);
    }
    if (data.opened_forwarding?.id === opened && byId("reader-forwarding")) byId("reader-forwarding").replaceChildren(forwardingStatus(data.opened_forwarding, data.forwarding_enabled));
    if (data.opened_webhook?.id === opened && byId("reader-webhook")) byId("reader-webhook").replaceChildren(webhookStatus(data.opened_webhook, data.webhook_enabled));
    byId("page-label").textContent = `Page ${page} of ${pages}`;
    byId("previous").disabled = page <= 1; byId("next").disabled = page >= pages; selection();
  } catch (error) { showError(error); }
}
async function openMessage(id) {
  const sequence = ++detailRequestNumber;
  try {
    const message = await api(`/api/messages/${id}/`, {});
    if (sequence !== detailRequestNumber) return;
    opened = id;
    const head = node("div", "reader-head"); head.append(node("div", "eyebrow", "RECEIVED MESSAGE"), node("h2", "reader-sender", message.sender), node("p", "muted", date(message.received_at)));
    const body = node("div", "message-body", message.text);
    const note = node("p", "footnote", message.pending_cleanup ? "Saved in your archive. Device cleanup is pending." : "Saved in your archive. Device slot cleared.");
    if (message.saved_parts < message.total_parts) head.append(node("p", "badge", `Incomplete message: ${message.saved_parts} of ${message.total_parts} parts saved.`));
    const forwarding = node("div", "reader-forwarding"); forwarding.id = "reader-forwarding";
    forwarding.append(forwardingStatus(message, message.forwarding_enabled));
    const webhook = node("div", "reader-webhook"); webhook.id = "reader-webhook";
    webhook.append(webhookStatus(message, message.webhook_enabled));
    byId("reader").replaceChildren(head, forwarding, webhook, body, note); await load();
  } catch (error) { showError(error); }
}
function renderPhone(data) {
  phoneBusy = ["queued", "refreshing"].includes(data.state);
  byId("phone-number").textContent = data.numbers.length ? data.numbers.join(" · ") : (phoneBusy ? "Checking…" : "Not available");
  byId("phone-detail").textContent = ({
    waiting: "Waiting for the first device check.",
    queued: "Waiting for the importer to check the device…",
    refreshing: "Reading device information…",
    ok: "Device information is checked automatically every hour",
    empty: "This SIM does not provide a phone number.",
    unconfigured: "Configure the LTE SSH connection to read the number.",
    error: data.numbers.length ? "Could not update the SIM phone number. Showing the last saved number." : data.error
  })[data.state] || "Waiting for device information";
  byId("phone-time").textContent = data.checked_at ? `Last checked ${date(data.checked_at)}` : "";
  byId("phone-status").classList.toggle("has-error", data.state === "error");
  byId("refresh-phone").disabled = phoneBusy || data.state === "unconfigured";
  byId("refresh-phone").textContent = phoneBusy ? "Updating…" : "Update from device";
}
const deviceCatalogRoot = "https://static.ui.com/fingerprint/ui/";
const catalogList = (value) => Array.isArray(value) ? value : [];
const deviceIdentifier = (value) => typeof value === "string" ? value.trim().toUpperCase() : "";
const deviceSymbol = byId("device-symbol");
const deviceFallback = deviceSymbol.firstElementChild;
let deviceImage, deviceImageModel = "";
let deviceImages = new Map(), catalogRequest, catalogRefreshAt = 0;

function indexDeviceImages(devices) {
  const images = new Map();
  for (const device of devices) {
    if (typeof device?.id !== "string" || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(device.id)) continue;
    const variant = ["nopadding", "default"].find((name) => {
      const hash = device.images?.[name];
      return typeof hash === "string" && /^[a-f0-9]{32}$/i.test(hash);
    });
    if (!variant) continue;

    const hash = device.images[variant];
    const source = `${deviceCatalogRoot}images/${device.id}/${variant}/${hash}.png`;
    const identifiers = [
      device.id, device.sku, device.sysid, device.unifi?.network?.model,
      ...catalogList(device.shortnames), ...catalogList(device.sysids),
      ...catalogList(device.triplets).flatMap((triplet) => [triplet?.k1, triplet?.k2, triplet?.k3]),
    ];
    for (const value of identifiers) {
      const identifier = deviceIdentifier(value);
      if (!identifier) continue;
      if (!images.has(identifier)) images.set(identifier, {hash, source});
      else if (images.get(identifier)?.hash !== hash) images.set(identifier, null);
    }
  }
  return images;
}

function refreshDeviceCatalog() {
  if (!catalogRequest && Date.now() >= catalogRefreshAt) {
    catalogRequest = fetch(`${deviceCatalogRoot}public.json`, {
      credentials: "omit", referrerPolicy: "no-referrer", redirect: "error",
      signal: AbortSignal.timeout?.(8000),
    }).then(async (response) => {
      if (!response.ok) throw new Error("Could not load the UniFi device catalog.");
      const catalog = await response.json();
      if (!Array.isArray(catalog?.devices)) throw new Error("Invalid UniFi device catalog.");
      deviceImages = indexDeviceImages(catalog.devices);
      catalogRefreshAt = Date.now() + 86_400_000;
    }).catch(() => {
      catalogRefreshAt = Date.now() + 60_000;
    }).finally(() => {
      catalogRequest = undefined;
    });
  }
  return catalogRequest;
}

async function renderDeviceImage(value) {
  const model = deviceIdentifier(value);
  if (model !== deviceImageModel) {
    deviceImageModel = model;
    showDeviceImage();
  }
  if (!model) return;
  await refreshDeviceCatalog();
  if (model === deviceImageModel) showDeviceImage(deviceImages.get(model)?.source);
}

function showDeviceImage(source) {
  if (source === deviceImage?.src) return;
  deviceImage = undefined;
  deviceSymbol.replaceChildren(deviceFallback);
  if (!source) return;

  const image = new Image();
  image.alt = "";
  image.referrerPolicy = "no-referrer";
  image.addEventListener("load", () => {
    if (deviceImage === image) deviceSymbol.replaceChildren(image);
  }, {once: true});
  deviceImage = image;
  image.src = source;
}
function scheduleStatusCheck() {
  clearTimeout(statusTimer);
  if (phoneBusy || importInProgress()) statusTimer = setTimeout(syncStatus, 2000);
}
async function syncStatus() {
  const sequence = ++statusRequestNumber;
  clearTimeout(statusTimer);
  try {
    const data = await api("/api/status/");
    if (sequence !== statusRequestNumber) return;
    const wasImporting = importInProgress();
    importState = data.state;
    const empty = byId("empty-inbox");
    const emptyText = emptyInboxText();
    if (empty && empty.textContent !== emptyText) empty.textContent = emptyText;
    byId("sync-title").textContent = ({ok:"Inbox up to date", queued:"Import queued", syncing:"Importing messages", waiting:"Import not configured", warning:"Some slots need attention", error:"Connection needs attention", stale:"Importer unavailable"})[data.state] || "Waiting";
    byId("sync-detail").textContent = data.detail;
    byId("sync-time").textContent = data.last_success ? `Last import ${date(data.last_success)}` : "No completed import yet";
    byId("sync-dot").className = `dot ${data.state}`;
    byId("device-address").textContent = data.device.address || "Not configured";
    byId("device-model").textContent = data.device.model || "Not available";
    renderDeviceImage(data.device.model);
    byId("model-detail").textContent = data.device.error ? (data.device.model ? "Update failed · saved model" : "Could not read device model") : "Model reported by device";
    if (!requestingPhone) renderPhone(data.phone);
    if (firstStatus) {
      firstStatus = false;
      if ((data.phone.state === "error" || data.device.error) &&
          data.phone.state !== "unconfigured" && !phoneBusy) {
        void refreshPhone();
      }
    }
    const balance = data.balance;
    byId("home-balance").hidden = !balance || !balance.enabled;
    if (balance && balance.enabled) {
      byId("home-balance-amount").textContent = balance.amount == null ? "Not available" : `${balance.amount} ${balance.currency || ""}`;
      byId("home-balance").classList.toggle("low", balance.low);
      byId("home-balance-time").textContent = balance.checked_at ? "Last checked " + date(balance.checked_at) : "Awaiting the first check";
      byId("home-balance-detail").textContent = [
        balance.low ? "Low balance" : "", balance.stale ? "Last confirmed balance" : "",
      ].filter(Boolean).join(" · ");
    }
    if (wasImporting && !importInProgress() && canRefreshInbox()) await load();
  } catch (error) {
    if (sequence === statusRequestNumber) showError(error);
  } finally {
    if (sequence === statusRequestNumber) scheduleStatusCheck();
  }
}
async function refreshPhone() {
  if (requestingPhone || phoneBusy) return;
  requestingPhone = true;
  byId("refresh-phone").disabled = true;
  byId("refresh-phone").textContent = "Updating…";
  try {
    renderPhone(await api("/api/phone/refresh/", {}));
    if (!phoneBusy) void syncStatus();
    else scheduleStatusCheck();
  } catch (error) {
    byId("phone-detail").textContent = error.message;
    byId("phone-status").classList.add("has-error");
    byId("refresh-phone").disabled = false;
    byId("refresh-phone").textContent = "Update from device";
  } finally {
    requestingPhone = false;
  }
}
byId("refresh-phone").addEventListener("click", refreshPhone);
let debounce;
byId("search").addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(() => {page = 1; load();}, 250); });
byId("unread").addEventListener("change", () => {page = 1; load();});
byId("refresh").addEventListener("click", () => {byId("alert").hidden = true; load(); syncStatus();});
byId("previous").addEventListener("click", () => {if (page > 1) {page--; load();}});
byId("next").addEventListener("click", () => {if (page < pages) {page++; load();}});
byId("select-all").addEventListener("change", (event) => {const checked = event.target.checked; document.querySelectorAll(".message-checkbox").forEach((box) => {box.checked = checked; box.dispatchEvent(new Event("change"));}); selection();});
byId("delete").addEventListener("click", () => byId("delete-dialog").showModal());
byId("cancel-delete").addEventListener("click", () => byId("delete-dialog").close());
byId("confirm-delete").addEventListener("click", async () => {
  const ids = [...selected]; byId("confirm-delete").disabled = true;
  try { await api("/api/delete/", {ids}); if (ids.includes(opened)) {opened = null; byId("reader").replaceChildren(node("div", "empty", "Message deleted. Select another message to read."));} byId("delete-dialog").close(); await load(); }
  catch (error) {byId("delete-dialog").close(); showError(error);}
  finally {byId("confirm-delete").disabled = false;}
});
syncStatus().then(load);
setInterval(() => { if (!document.hidden) {syncStatus(); if (canRefreshInbox()) load();} }, 30000);
