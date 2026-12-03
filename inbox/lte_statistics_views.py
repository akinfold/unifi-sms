from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import lte_statistics
from .views import admin_required, initialized


@require_GET
def page(request):
    if not initialized():
        return redirect("setup")
    if not request.user.is_authenticated or not request.user.is_active or not request.user.is_staff:
        return redirect("login")
    return render(request, "inbox/lte_statistics.html")


@require_GET
@admin_required
@never_cache
def recent(request):
    try:
        return JsonResponse(lte_statistics.recent_payload(request.GET.get("period", "24h")))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@require_GET
@admin_required
@never_cache
def history(request):
    try:
        return JsonResponse(lte_statistics.history_payload(
            request.GET.get("from") or None,
            request.GET.get("to") or None,
            request.GET.get("group", "day"),
        ))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
