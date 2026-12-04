"""verify_metrics: the admin Metrics page renders, filters change the numbers, access is superuser-only, CSV exports."""
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ["testserver"]
settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
settings.NOTIFY_ASYNC = False
from decimal import Decimal
from django.contrib.auth.models import Group, User
from django.test import Client
from django.test.utils import setup_test_environment
from django.urls import reverse
from orders.models import Order, OrderStatus
from core import metrics
setup_test_environment()

def ok(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  -> " + str(extra)) if extra else ""))
    assert cond, label

User.objects.filter(username__in=["mx_boss", "mx_seller"]).delete()
boss = User.objects.create_superuser("mx_boss", "b@example.com", "pw12345!x")
seller = User.objects.create_user("mx_seller", "s@example.com", "pw12345!x", is_staff=True)
seller.groups.add(Group.objects.get(name=settings.SELLER_GROUP_NAME))
url = reverse("admin_metrics")

print("\n=== ACCESS ===")
sc = Client(); sc.force_login(seller)
ok("seller is refused", sc.get(url).status_code == 403)
ok("anonymous is redirected to login", Client().get(url).status_code == 302)
bc = Client(); bc.force_login(boss)
ok("superuser sees the page", bc.get(url).status_code == 200)
ok("admin index links to it", b"Sales &amp; store metrics" in bc.get("/admin/").content)

print("\n=== NUMBERS ===")
all_time = metrics.parse_filters({"preset": "all"})
m = metrics.build_metrics(all_time)
valid = Order.objects.exclude(status=OrderStatus.CANCELLED)
ok("revenue equals sum of non-cancelled totals",
   m["kpi"]["revenue"] == sum((o.total for o in valid), Decimal("0")), m["kpi"]["revenue"])
ok("order count matches", m["kpi"]["orders"] == valid.count(), m["kpi"]["orders"])
ok("charts built", m["revenue_chart"] is None or len(m["revenue_chart"]["bars"]) >= 1)
first = Order.objects.order_by("placed_at").first()
if first:
    f = metrics.parse_filters({"preset": "all", "status": first.status})
    ok("status filter narrows orders", metrics.filtered_orders(f).count() == Order.objects.filter(status=first.status).count())
    f = metrics.parse_filters({"preset": "all", "wilaya": first.delivery_wilaya, "payment_method": first.payment_method})
    ok("combined filters work", metrics.filtered_orders(f).filter(pk=first.pk).exists())
    d = first.placed_at.date().isoformat()
    f = metrics.parse_filters({"date_from": d, "date_to": d})
    ok("custom date range includes that day's order", metrics.filtered_orders(f).filter(pk=first.pk).exists())
    ok("custom range sets preset", f["preset"] == "custom")
bad = metrics.parse_filters({"preset": "zzz", "status": "nope", "category": "abc", "date_from": "garbage"})
ok("invalid input falls back safely", bad["preset"] == "30d" and bad["status"] == "" and bad["category"] == "")

print("\n=== PAGE + EXPORT ===")
for qs in ["", "?preset=all", "?preset=ytd&group=month", "?preset=7d&status=delivered&customer=guest",
           "?product_type=motorcycle&preset=all", "?date_from=2026-01-01&date_to=2026-12-31&group=week"]:
    r = bc.get(url + qs)
    ok(f"renders {qs or '(default)'}", r.status_code == 200 and b"Revenue over time" in r.content, r.status_code)
r = bc.get(url + "?preset=all&export=csv")
ok("CSV export", r.status_code == 200 and r["Content-Type"].startswith("text/csv") and b"reference" in r.content)
rows = r.content.decode("utf-8-sig").strip().splitlines()
ok("CSV rows match filtered orders", len(rows) - 1 == Order.objects.count(), len(rows) - 1)

boss.delete(); seller.delete()
print("\nAll metrics checks passed.")
