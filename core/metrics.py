"""
core.metrics

Query layer behind the admin "Metrics" page (core/admin_views.py).

All filtering happens in one place (`parse_filters` -> `filtered_orders`) so
the KPIs, charts, tables and the CSV export always describe exactly the same
set of orders.

Definitions
- Revenue / orders / AOV count every order in the range that is not
  CANCELLED ("booked" sales). Cancelled orders are reported separately.
- "Delivered revenue" is the subset already in DELIVERED status.
- Time series are bucketed in Python (local time) rather than with
  TruncDay & co: on MySQL those need the server's timezone tables loaded,
  which shared hosting often lacks, and would silently return NULL.
- Product / category filters keep the orders that contain a matching line;
  product tables then only count the matching lines.
"""

import csv
from collections import OrderedDict, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import Lower
from django.utils import timezone

from catalog.models import Category, Product, ProductType
from core.constants import get_wilaya_name, wilaya_choices
from orders.models import (
    DeliveryMethod, Order, OrderItem, OrderStatus, PaymentMethod, PaymentState,
)

ZERO = Decimal("0")

PRESETS = [
    ("today", "Today"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("90d", "Last 90 days"),
    ("month", "This month"),
    ("ytd", "Year to date"),
    ("all", "All time"),
]
GROUPS = [("auto", "Auto"), ("day", "Day"), ("week", "Week"), ("month", "Month")]
LINE_REVENUE = ExpressionWrapper(
    F("unit_price_snapshot") * F("quantity"),
    output_field=DecimalField(max_digits=14, decimal_places=2),
)


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def _parse_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _aware(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def parse_filters(params):
    """Turns request.GET into a cleaned filter dict (invalid values fall back to 'no filter')."""
    today = timezone.localdate()
    preset = params.get("preset") or "30d"
    date_from, date_to = _parse_date(params.get("date_from")), _parse_date(params.get("date_to"))

    if date_from or date_to:
        preset = "custom"
        date_to = date_to or today
        if date_from and date_from > date_to:
            date_from, date_to = date_to, date_from
    else:
        if preset not in dict(PRESETS):
            preset = "30d"
        date_to = today
        date_from = {
            "today": today,
            "7d": today - timedelta(days=6),
            "30d": today - timedelta(days=29),
            "90d": today - timedelta(days=89),
            "month": today.replace(day=1),
            "ytd": today.replace(month=1, day=1),
            "all": None,
        }[preset]

    def choice(name, valid):
        value = params.get(name, "")
        return value if value in valid else ""

    category = params.get("category", "")
    category = int(category) if category.isdigit() and Category.objects.filter(pk=category).exists() else ""

    return {
        "preset": preset,
        "date_from": date_from,
        "date_to": date_to,
        "group": choice("group", dict(GROUPS)) or "auto",
        "status": choice("status", OrderStatus.values),
        "payment_method": choice("payment_method", PaymentMethod.values),
        "payment_state": choice("payment_state", PaymentState.values),
        "delivery_method": choice("delivery_method", DeliveryMethod.values),
        "wilaya": choice("wilaya", {code for code, _ in wilaya_choices()}),
        "product_type": choice("product_type", ProductType.values),
        "category": category,
        "customer": choice("customer", {"registered", "guest"}),
    }


def date_bounds(filters):
    """(start, end) aware datetimes, end exclusive; None for an open side."""
    start = _aware(filters["date_from"]) if filters["date_from"] else None
    end = _aware(filters["date_to"] + timedelta(days=1)) if filters["date_to"] else None
    return start, end


def _item_filter(filters):
    q = Q()
    if filters["product_type"]:
        q &= Q(product__product_type=filters["product_type"])
    if filters["category"]:
        q &= Q(product__category_id=filters["category"])
    return q


def filtered_orders(filters, start=None, end=None):
    """Orders matching every filter. `start`/`end` override the filters' own range (previous-period lookups)."""
    if start is None and end is None:
        start, end = date_bounds(filters)
    qs = Order.objects.all()
    if start:
        qs = qs.filter(placed_at__gte=start)
    if end:
        qs = qs.filter(placed_at__lt=end)
    for field in ("status", "payment_method", "payment_state", "delivery_method"):
        if filters[field]:
            qs = qs.filter(**{field: filters[field]})
    if filters["wilaya"]:
        qs = qs.filter(delivery_wilaya=filters["wilaya"])
    if filters["customer"] == "registered":
        qs = qs.filter(user__isnull=False)
    elif filters["customer"] == "guest":
        qs = qs.filter(user__isnull=True)
    item_q = _item_filter(filters)
    if item_q:
        qs = qs.filter(pk__in=OrderItem.objects.filter(item_q).values("order_id"))
    return qs


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pct(current, previous):
    if not previous:
        return None
    return float((Decimal(current) - Decimal(previous)) / Decimal(previous) * 100)


def _share(value, total):
    return float(value / total * 100) if total else 0.0


def _bucket_key(day, group):
    if group == "week":
        return day - timedelta(days=day.weekday())
    if group == "month":
        return day.replace(day=1)
    return day


def _next_bucket(day, group):
    if group == "week":
        return day + timedelta(days=7)
    if group == "month":
        return (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return day + timedelta(days=1)


def _bucket_label(day, group):
    if group == "month":
        return day.strftime("%b %Y")
    return day.strftime("%d %b")


def resolve_group(filters, first_order_day=None):
    if filters["group"] != "auto":
        return filters["group"]
    start = filters["date_from"] or first_order_day
    span = ((filters["date_to"] or timezone.localdate()) - start).days + 1 if start else 1
    return "day" if span <= 31 else "week" if span <= 180 else "month"


def bar_chart(points, width=900, height=220):
    """
    Server-side SVG geometry for a bar chart so the page needs no JS
    library (and nothing from a CDN). `points` = [(label, value, tooltip)].
    """
    if not points:
        return None
    top, bottom, left = 12, 26, 4
    plot_h, plot_w = height - top - bottom, width - left - 4
    peak = max((float(v) for _, v, _ in points), default=0) or 1.0
    slot = plot_w / len(points)
    bar_w = max(min(slot * 0.72, 46), 1.5)
    every = max(1, round(len(points) / 12))
    bars = []
    for i, (label, value, tip) in enumerate(points):
        h = float(value) / peak * plot_h
        bars.append({
            "x": round(left + i * slot + (slot - bar_w) / 2, 2),
            "y": round(top + plot_h - h, 2),
            "w": round(bar_w, 2),
            "h": round(h, 2),
            "cx": round(left + i * slot + slot / 2, 2),
            "label": label if i % every == 0 else "",
            "tip": tip,
        })
    return {"width": width, "height": height, "label_y": height - 8,
            "base_y": top + plot_h, "bars": bars, "peak": peak}


def _hbars(rows, value_key):
    """Adds a 0-100 `pct` to each row relative to the largest, for CSS bars."""
    peak = max((float(r[value_key]) for r in rows), default=0) or 1.0
    for r in rows:
        r["pct"] = round(float(r[value_key]) / peak * 100, 1)
    return rows


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def _kpis(orders):
    valid = orders.exclude(status=OrderStatus.CANCELLED)
    agg = valid.aggregate(
        revenue=Sum("total"), count=Count("id"), shipping=Sum("shipping_cost"),
        discounts=Sum("discount_amount"), vat=Sum("vat_amount"),
    )
    revenue, count = agg["revenue"] or ZERO, agg["count"] or 0
    delivered = valid.filter(status=OrderStatus.DELIVERED).aggregate(r=Sum("total"))["r"] or ZERO
    units = OrderItem.objects.filter(order__in=valid).aggregate(u=Sum("quantity"))["u"] or 0
    return {
        "revenue": revenue, "orders": count,
        "aov": (revenue / count).quantize(Decimal("0.01")) if count else ZERO,
        "units": units, "delivered_revenue": delivered,
        "shipping": agg["shipping"] or ZERO, "discounts": agg["discounts"] or ZERO,
        "vat": agg["vat"] or ZERO,
    }


def build_metrics(filters):
    start, end = date_bounds(filters)
    orders = filtered_orders(filters)
    valid = orders.exclude(status=OrderStatus.CANCELLED)
    item_q = _item_filter(filters)

    kpi = _kpis(orders)
    total_orders = orders.count()
    cancelled = orders.filter(status=OrderStatus.CANCELLED).count()

    # Previous period of identical length, only when both ends are known.
    previous = None
    if start and end:
        span = end - start
        prev = _kpis(filtered_orders(filters, start - span, start))
        previous = {
            "revenue": _pct(kpi["revenue"], prev["revenue"]),
            "orders": _pct(kpi["orders"], prev["orders"]),
            "aov": _pct(kpi["aov"], prev["aov"]),
            "units": _pct(kpi["units"], prev["units"]),
        }

    # -- time series (Python-side bucketing, local time) --
    rows = list(orders.values_list("placed_at", "total", "status"))
    first_day = timezone.localtime(min(r[0] for r in rows)).date() if rows else None
    group = resolve_group(filters, first_day)
    revenue_by, count_by = defaultdict(Decimal), defaultdict(int)
    for placed_at, total, status in rows:
        if status == OrderStatus.CANCELLED:
            continue
        key = _bucket_key(timezone.localtime(placed_at).date(), group)
        revenue_by[key] += total
        count_by[key] += 1
    series_start = filters["date_from"] or first_day
    series_end = filters["date_to"] or timezone.localdate()
    revenue_pts, order_pts = [], []
    if series_start:
        cursor = _bucket_key(series_start, group)
        guard = 0
        while cursor <= series_end and guard < 800:
            label = _bucket_label(cursor, group)
            rev, cnt = revenue_by.get(cursor, ZERO), count_by.get(cursor, 0)
            revenue_pts.append((label, rev, f"{label}: {rev:,.0f} DA ({cnt} orders)"))
            order_pts.append((label, cnt, f"{label}: {cnt} orders"))
            cursor, guard = _next_bucket(cursor, group), guard + 1

    # -- breakdowns --
    status_labels = dict(OrderStatus.choices)
    by_status = _hbars([
        {"label": status_labels.get(r["status"], r["status"]), "count": r["n"], "value": r["t"] or ZERO}
        for r in orders.values("status").annotate(n=Count("id"), t=Sum("total")).order_by("-n")
    ], "count")

    def breakdown(field, labels):
        return _hbars([
            {"label": labels.get(r[field], r[field] or "—"), "count": r["n"], "value": r["t"] or ZERO}
            for r in valid.values(field).annotate(n=Count("id"), t=Sum("total")).order_by("-t")
        ], "value")

    by_payment = breakdown("payment_method", dict(PaymentMethod.choices))
    by_delivery = breakdown("delivery_method", dict(DeliveryMethod.choices))
    by_wilaya = _hbars([
        {"label": get_wilaya_name(r["delivery_wilaya"]), "count": r["n"], "value": r["t"] or ZERO}
        for r in valid.values("delivery_wilaya").annotate(n=Count("id"), t=Sum("total")).order_by("-t")[:10]
    ], "value")

    # -- product side --
    lines = OrderItem.objects.filter(order__in=valid)
    if item_q:
        lines = lines.filter(item_q)
    line_total = lines.aggregate(t=Sum(LINE_REVENUE))["t"] or ZERO
    top_products = [
        {"name": r["name"], "units": r["units"], "revenue": r["revenue"] or ZERO,
         "share": _share(r["revenue"] or ZERO, line_total)}
        for r in lines.values("product_id").annotate(
            name=Max("product_name_snapshot"), units=Sum("quantity"), revenue=Sum(LINE_REVENUE)
        ).order_by("-revenue")[:10]
    ]
    by_category = _hbars([
        {"label": r["product__category__name"] or "(deleted product)", "count": r["units"],
         "value": r["revenue"] or ZERO}
        for r in lines.values("product__category__name").annotate(
            units=Sum("quantity"), revenue=Sum(LINE_REVENUE)
        ).order_by("-revenue")
    ], "value")
    by_type = _hbars([
        {"label": dict(ProductType.choices).get(r["product__product_type"], "(deleted product)"),
         "count": r["units"], "value": r["revenue"] or ZERO}
        for r in lines.values("product__product_type").annotate(
            units=Sum("quantity"), revenue=Sum(LINE_REVENUE)
        ).order_by("-revenue")
    ], "value")

    # -- customers --
    User = get_user_model()
    new_users = User.objects.filter(is_staff=False)
    if start:
        new_users = new_users.filter(date_joined__gte=start)
    if end:
        new_users = new_users.filter(date_joined__lt=end)
    buyers = {e for e in valid.annotate(e=Lower("contact_email")).values_list("e", flat=True)}
    returning = set()
    if start and buyers:
        buyer_list = list(buyers)
        for i in range(0, len(buyer_list), 500):
            returning |= set(
                Order.objects.filter(placed_at__lt=start).exclude(status=OrderStatus.CANCELLED)
                .annotate(e=Lower("contact_email")).filter(e__in=buyer_list[i:i + 500])
                .values_list("e", flat=True)
            )
    registered_orders = valid.filter(user__isnull=False).count()

    # -- live operational numbers (deliberately ignore the filters) --
    from cart.models import Cart

    carts = list(Cart.objects.filter(items__isnull=False).distinct().prefetch_related("items__product"))
    live = {
        "awaiting_fulfilment": Order.objects.filter(status=OrderStatus.PROCESSING).count(),
        "proofs_to_review": Order.objects.filter(payment_state=PaymentState.UNDER_REVIEW).count(),
        "open_carts": len(carts),
        "open_cart_value": sum((c.subtotal for c in carts), start=ZERO),
        "low_stock": list(
            Product.objects.filter(is_active=True, is_pre_order=False, stock_quantity__lte=3)
            .order_by("stock_quantity", "name")[:8]
        ),
    }

    return {
        "kpi": kpi, "previous": previous, "total_orders": total_orders,
        "cancelled": cancelled, "cancel_rate": _share(cancelled, total_orders),
        "group": group,
        "revenue_chart": bar_chart(revenue_pts), "orders_chart": bar_chart(order_pts),
        "by_status": by_status, "by_payment": by_payment, "by_delivery": by_delivery,
        "by_wilaya": by_wilaya, "by_category": by_category, "by_type": by_type,
        "top_products": top_products, "lines_total": line_total,
        "customers": {
            "new": new_users.count(), "buyers": len(buyers),
            "returning": len(buyers & returning), "new_buyers": len(buyers - returning),
            "registered_share": _share(registered_orders, kpi["orders"]),
        },
        "live": live,
        "recent_orders": list(orders.select_related("user")[:10]),
    }


def export_csv(filters, response):
    writer = csv.writer(response)
    writer.writerow([
        "reference", "placed_at", "status", "payment_method", "payment_state", "delivery_method",
        "wilaya", "customer", "email", "phone", "subtotal", "discount", "shipping", "vat", "total",
    ])
    for o in filtered_orders(filters).order_by("placed_at").iterator():
        writer.writerow([
            o.reference, timezone.localtime(o.placed_at).strftime("%Y-%m-%d %H:%M"), o.status,
            o.payment_method, o.payment_state, o.delivery_method, get_wilaya_name(o.delivery_wilaya),
            f"{o.contact_first_name} {o.contact_last_name}", o.contact_email, o.contact_phone,
            o.subtotal, o.discount_amount, o.shipping_cost, o.vat_amount, o.total,
        ])
    return response
