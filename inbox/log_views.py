import tempfile
import zipfile

from django.http import FileResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import audit
from .views import admin_required


@never_cache
@admin_required
@require_GET
def logs(request):
    return render(request, "inbox/logs.html", {"streams": audit.STREAMS})


@never_cache
@admin_required
@require_GET
def entries(request):
    args = request.GET
    if any(key not in {"stream", "before", "after"} or len(values) != 1
           for key, values in args.lists()):
        return JsonResponse({"error": "Invalid log query."}, status=400)
    try:
        page = audit.read_entries(
            args.get("stream", "access"), before=args.get("before"), after=args.get("after"),
        )
    except ValueError:
        return JsonResponse({"error": "Invalid log or cursor."}, status=400)
    return JsonResponse(page)


@never_cache
@admin_required
@require_GET
def download(request):
    archive = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
            for stream in audit.STREAMS:
                with bundle.open(stream + ".log", "w") as target:
                    audit.copy_snapshot(stream, target)
        archive.seek(0)
        filename = timezone.now().strftime("unifi-sms-logs-%Y%m%dT%H%M%SZ.zip")
        return FileResponse(archive, as_attachment=True, filename=filename, content_type="application/zip")
    except BaseException:
        archive.close()
        raise
