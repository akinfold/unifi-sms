from django import forms
from django.contrib import messages
from django.core import signing
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import audit, recovery
from .connection import get_connection
from .models import DeviceRecovery, DeviceRecoveryReport
from .views import admin_required


class RecoveryForm(forms.Form):
    enabled = forms.BooleanField(required=False)
    recipient = forms.EmailField(required=False, max_length=254, label="Report email address")
    device = forms.CharField(widget=forms.HiddenInput, required=False)

    def clean(self):
        data = super().clean()
        if data.get("enabled") and "recipient" in data and not data["recipient"]:
            self.add_error("recipient", "Enter an email address for recovery reports.")
        return data


@never_cache
@admin_required
@require_http_methods(["GET", "POST"])
def settings(request):
    if request.method == "POST" and request.POST.get("enabled") != "on":
        recovery.disable()
        messages.success(request, "Automatic recovery is off.")
        return redirect("recovery-settings")

    try:
        config = get_connection()
    except ValueError as exc:
        audit.event("error", "recovery.config_unavailable", exception=exc)
        config = None
    state = DeviceRecovery.objects.filter(pk=1).first()
    device = recovery.identity(config) if config and config.configured else ""
    linked = state and state.connection_id == device and bool(device)
    enabled = bool(state and state.enabled and (linked or not device))
    signer = signing.Signer(salt="recovery-settings")
    form = RecoveryForm(request.POST if request.method == "POST" else None, initial={
        "enabled": enabled,
        "recipient": state.recipient if linked else "",
        "device": signer.sign(device),
    })
    if form.is_valid():
        if not device:
            form.add_error(None, "Connect a trusted device before enabling automatic recovery.")
        elif form.cleaned_data["device"] != signer.sign(device):
            form.add_error(None, "The trusted device changed. Reload the page before enabling recovery.")
        else:
            try:
                recovery.configure(config, enabled=True, recipient=form.cleaned_data["recipient"])
            except ValueError as exc:
                audit.event("error", "recovery.configuration_failed", exception=exc)
                form.add_error(None, "Check the SMTP settings and trusted device before enabling recovery.")
            else:
                messages.success(request, "Automatic recovery is on.")
                return redirect("recovery-settings")
    if form.errors:
        audit.event("error", "recovery.settings_invalid")
    return render(request, "inbox/recovery_settings.html", {
        "form": form, "device_ready": bool(device), "enabled": enabled,
        "state": state if linked else None, "host": config.host if device else "",
        "pending": DeviceRecoveryReport.objects.filter(sent_at__isnull=True).count(),
    })
