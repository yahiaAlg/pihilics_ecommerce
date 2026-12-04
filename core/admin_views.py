"""Admin "Metrics" page: sales and store statistics with filters. Superusers only."""

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from catalog.models import Category, ProductType
from core.constants import wilaya_choices
from core import metrics
from orders.models import DeliveryMethod, OrderStatus, PaymentMethod, PaymentState


def metrics_view(request):
    # Financial figures: store owner only. Sellers (Commercial group) never see this.
    if not request.user.is_superuser:
        raise PermissionDenied

    filters = metrics.parse_filters(request.GET)

    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="pihilics-orders-{timezone.localdate():%Y%m%d}.csv"'
        )
        response.write("\ufeff")  # BOM so Excel opens accents correctly
        return metrics.export_csv(filters, response)

    query = request.GET.copy()
    query.pop("export", None)
    context = {
        **admin.site.each_context(request),
        "title": "Metrics",
        "filters": filters,
        "m": metrics.build_metrics(filters),
        "presets": metrics.PRESETS,
        "groups": metrics.GROUPS,
        "status_choices": OrderStatus.choices,
        "payment_method_choices": PaymentMethod.choices,
        "payment_state_choices": PaymentState.choices,
        "delivery_choices": DeliveryMethod.choices,
        "product_type_choices": ProductType.choices,
        "wilaya_choices": wilaya_choices(),
        "categories": Category.objects.order_by("product_type", "name"),
        "querystring": query.urlencode(),
    }
    return render(request, "admin/metrics.html", context)
