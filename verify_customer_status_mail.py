"""
verify_customer_status_mail

The customer who placed an order is emailed when admin OR commercial staff
change its status (carrying carrier/tracking), or advance its shipment
tracking without a status change. Uses locmem mail.
"""
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ["testserver"]
settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
settings.NOTIFY_ASYNC = False

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.test.utils import setup_test_environment
setup_test_environment()

from cart.models import Cart
from cart.utils import add_item_to_cart
from catalog.models import Product
from orders.models import Order, OrderStatus
from orders.utils import create_order_from_cart

CUSTOMER = "status.customer@example.com"


def ok(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  -> " + str(extra)) if extra else ""))
    assert cond, label


def html(m):
    return dict((ct, b) for b, ct in m.alternatives)[("text/html")]


def to_customer(part):
    return [m for m in mail.outbox if CUSTOMER in m.to and part in m.subject]


def formset_data(page, order, overrides=None):
    """Re-post every inline untouched, with optional per-stage overrides {stage: {field: value}}."""
    fs = {}
    for inline in page.context["inline_admin_formsets"]:
        p = inline.formset.prefix
        fs[p + "-TOTAL_FORMS"] = inline.formset.total_form_count()
        fs[p + "-INITIAL_FORMS"] = inline.formset.initial_form_count()
        fs[p + "-MIN_NUM_FORMS"] = 0
        fs[p + "-MAX_NUM_FORMS"] = 1000
        for f in inline.formset.forms:
            for name in f.fields:
                val = f[name].value()
                if name == "occurred_at":  # admin splits this into date + time inputs
                    if val:
                        fs[f"{f.prefix}-occurred_at_0"] = val.strftime("%Y-%m-%d")
                        fs[f"{f.prefix}-occurred_at_1"] = val.strftime("%H:%M:%S")
                    continue
                if name == "id" or val is not None:
                    fs[f"{f.prefix}-{name}"] = "" if val is None else val
            if f.instance.pk:
                fs[f"{f.prefix}-{f._meta.model._meta.pk.name}"] = f.instance.pk
                fs[f"{f.prefix}-order"] = order.pk
                for k, v in (overrides or {}).get(getattr(f.instance, "stage", None), {}).items():
                    fs[f"{f.prefix}-{k}"] = v
    return fs


def fresh_order(user):
    cart, _ = Cart.objects.get_or_create(user=user)
    cart.items.all().delete()
    add_item_to_cart(cart, Product.objects.filter(is_active=True).first(), quantity=1)
    return create_order_from_cart(
        cart, user=user, contact_first_name="Sam", contact_last_name="Buyer",
        contact_email=CUSTOMER, contact_phone="0555000222",
        delivery_street="1 rue Test", delivery_city="Sétif", delivery_postal_code="19000",
        delivery_wilaya="19", payment_method="manual",
    )


cache.clear()
User.objects.filter(username__in=["cs_customer", "cs_seller", "cs_boss"]).delete()
group = Group.objects.get(name=settings.SELLER_GROUP_NAME)
customer = User.objects.create_user("cs_customer", CUSTOMER, "pw12345!xyz")
seller = User.objects.create_user("cs_seller", "cs.seller@example.com", "pw12345!xyz", is_staff=True)
seller.groups.add(group)
boss = User.objects.create_user("cs_boss", "cs.boss@example.com", "pw12345!xyz", is_staff=True, is_superuser=True)
sc, bc = Client(), Client()
sc.force_login(seller); bc.force_login(boss)

print("\n=== ADMIN CHANGES STATUS (with tracking in the same submit) ===")
order = fresh_order(customer)
page = bc.get(f"/admin/orders/order/{order.pk}/change/")
data = formset_data(page, order, {"shipped": {"carrier": "Yalidine", "tracking_number": "YAL123456", "is_complete": "on"}})
mail.outbox = []
r = bc.post(f"/admin/orders/order/{order.pk}/change/", {"status": OrderStatus.SHIPPED, **data})
order.refresh_from_db()
ok("status saved", order.status == OrderStatus.SHIPPED, f"{r.status_code} {order.status}")
m = to_customer("Shipped")
ok("customer emailed once", len(m) == 1, [x.subject for x in mail.outbox])
ok("mail has tracking number + carrier", "YAL123456" in html(m[0]) and "Yalidine" in html(m[0]))
ok("no extra shipping-update mail", not to_customer("Shipping Update"))

print("\n=== COMMERCIAL STAFF CHANGES STATUS ===")
order = fresh_order(customer)
page = sc.get(f"/admin/orders/order/{order.pk}/change/")
data = formset_data(page, order)
mail.outbox = []
r = sc.post(f"/admin/orders/order/{order.pk}/change/", {"status": OrderStatus.DELIVERED, **data})
order.refresh_from_db()
ok("status saved by seller", order.status == OrderStatus.DELIVERED, f"{r.status_code} {order.status}")
ok("customer emailed", len(to_customer("Delivered")) == 1, [x.subject for x in mail.outbox])
ok("admin still told about seller change", any("updated by" in x.subject for x in mail.outbox))

print("\n=== TRACKING ONLY (status unchanged) ===")
order = fresh_order(customer)
page = sc.get(f"/admin/orders/order/{order.pk}/change/")
data = formset_data(page, order, {"manufacturing": {"is_complete": "on"}, "shipped": {"tracking_number": "ZR778899", "carrier": "ZR Express"}})
mail.outbox = []
sc.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **data})
m = to_customer("Shipping Update")
ok("customer gets a shipping update", len(m) == 1, [x.subject for x in mail.outbox])
ok("lists stage + tracking number", "Manufacturing" in html(m[0]) and "ZR778899" in html(m[0]))
mail.outbox = []
sc.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **formset_data(sc.get(f'/admin/orders/order/{order.pk}/change/'), order)})
ok("no mail when nothing changed", not to_customer(""), [x.subject for x in mail.outbox])

print("\n=== EVERY TRACKING FIELD IS REPORTED (date, un-complete, position, remove) ===")
order = fresh_order(customer)
bc.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **formset_data(bc.get(f"/admin/orders/order/{order.pk}/change/"), order, {"quality_check": {"is_complete": "on", "occurred_at_0": "2026-12-01", "occurred_at_1": "08:00:00"}})})
mail.outbox = []
page = bc.get(f"/admin/orders/order/{order.pk}/change/")
data = formset_data(page, order, {
    "quality_check": {"is_complete": "", "occurred_at_0": "2026-12-03", "occurred_at_1": "09:30:00", "sort_order": 7},
    "delivered": {"DELETE": "on"},
})
data = {k: v for k, v in data.items() if not (k.endswith("-is_complete") and v == "")}
bc.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **data})
m = to_customer("Shipping Update")
ok("customer gets one update", len(m) == 1, [x.subject for x in mail.outbox])
body = html(m[0])
ok("date/time change shown old -> new", "01 Dec 2026, 08:00" in body and "03 Dec 2026, 09:30" in body)
ok("un-completing shown", "Completed" in body and "Pending" in body)
ok("position change shown", "Position in timeline" in body)
ok("removed stage shown", "Stage removed: Delivered" in body)
cc = Client(); cc.force_login(customer)
from django.urls import reverse
tp = cc.get(reverse("orders:order_track", args=[order.reference]))
tbody = tp.content.decode()
ok("tracking page reflects the edits (removed stage is gone)", tp.status_code == 200 and "Delivered" not in tbody, tp.status_code)
ok("tracking page shows new date", "Dec. 3, 2026" in tbody and "9:30 AM" in tbody)

print("\n=== STATUS FOLLOWS THE LATEST COMPLETED STAGE ===")
def tick(order, client, stages, status=None):
    page = client.get(f"/admin/orders/order/{order.pk}/change/")
    data = formset_data(page, order, {st: {"is_complete": "True" if on else "False"} for st, on in stages.items()})
    for k in [k for k, v in data.items() if k.endswith("-is_complete") and v == "False"]:
        del data[k]
    client.post(f"/admin/orders/order/{order.pk}/change/", {"status": status or order.status, **data})
    order.refresh_from_db()

order = fresh_order(customer); mail.outbox = []
tick(order, bc, {"manufacturing": True, "quality_check": True, "shipped": True})
ok("several steps ticked -> status Shipped", order.status == OrderStatus.SHIPPED, order.status)
ok("customer got ONE mail, with the step changes", len(to_customer("")) == 1 and "Tracking changes" in html(to_customer("")[0]), [x.subject for x in mail.outbox])
mail.outbox = []
tick(order, sc, {"out_for_delivery": True, "delivered": True})
ok("delivered ticked by commercial staff -> status Delivered", order.status == OrderStatus.DELIVERED, order.status)
ok("customer mailed Delivered", len(to_customer("Delivered")) == 1, [x.subject for x in mail.outbox])
tick(order, bc, {"delivered": False, "out_for_delivery": False})
ok("un-ticking goes back to Shipped", order.status == OrderStatus.SHIPPED, order.status)
tick(order, bc, {"shipped": False, "quality_check": False, "manufacturing": False})
ok("nothing but Order Placed -> Processing", order.status == OrderStatus.PROCESSING, order.status)
order = fresh_order(customer)
tick(order, bc, {"manufacturing": True}, status=OrderStatus.DELIVERED)
ok("a status picked by hand wins", order.status == OrderStatus.DELIVERED, order.status)
order = fresh_order(customer); order.status = OrderStatus.CANCELLED; order.save(); mail.outbox = []
tick(order, bc, {"shipped": True})
ok("cancelled order is never revived", order.status == OrderStatus.CANCELLED, order.status)

print("\n=== A DATE ALONE (no tick) MAKES A STEP REACHED; LATEST DATE WINS ===")
import datetime as _dt
from django.utils import timezone as _tz
def set_dates(order, client, dates):
    page = client.get(f"/admin/orders/order/{order.pk}/change/")
    ov = {st: {"occurred_at_0": d.strftime("%Y-%m-%d"), "occurred_at_1": d.strftime("%H:%M:%S")} for st, d in dates.items()}
    client.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **formset_data(page, order, ov)})
    order.refresh_from_db()
now = _tz.now().replace(microsecond=0)
order = fresh_order(customer); mail.outbox = []
set_dates(order, bc, {"manufacturing": now - _dt.timedelta(hours=3), "quality_check": now - _dt.timedelta(hours=2), "shipped": now - _dt.timedelta(hours=1)})
ok("dated (unticked) Shipped step is the latest -> status Shipped", order.status == OrderStatus.SHIPPED, order.status)
ok("customer mailed Shipped", len(to_customer("Shipped")) == 1, [x.subject for x in mail.outbox])
tb = cc.get(reverse("orders:order_track", args=[order.reference])).content.decode() if False else None
cc2 = Client(); cc2.force_login(customer)
tb = cc2.get(reverse("orders:order_track", args=[order.reference])).content.decode()
ok("tracking page shows dated steps as done", tb.count("bx-check") >= 4, tb.count("bx-check"))
set_dates(order, bc, {"delivered": now + _dt.timedelta(days=3)})
ok("a FUTURE date is only a schedule -> status unchanged", order.status == OrderStatus.SHIPPED, order.status)
set_dates(order, bc, {"delivered": now - _dt.timedelta(minutes=5)})
ok("latest past date is Delivered -> status Delivered", order.status == OrderStatus.DELIVERED, order.status)
set_dates(order, bc, {"delivered": now - _dt.timedelta(hours=10)})
ok("the step with the LATEST date wins, not the furthest one", order.status == OrderStatus.SHIPPED, order.status)

print("\n=== ADMIN CAN DELETE ORDERS; COMMERCIAL STAFF CANNOT ===")
from catalog.models import Product as P
order = fresh_order(customer)
prod = order.items.first().product; stock_before = P.objects.get(pk=prod.pk).stock_quantity
ok("seller gets 403 on delete", sc.get(f"/admin/orders/order/{order.pk}/delete/").status_code == 403)
ok("admin sees delete page", bc.get(f"/admin/orders/order/{order.pk}/delete/").status_code == 200)
r = bc.post(f"/admin/orders/order/{order.pk}/delete/", {"post": "yes"})
ok("admin deletes the order", r.status_code == 302 and not Order.objects.filter(pk=order.pk).exists(), r.status_code)
ok("its items and tracking went with it", not order.items.exists() and not order.shipment_events.exists())
ok("stock of a processing order is restored", P.objects.get(pk=prod.pk).stock_quantity == stock_before + 1, (stock_before, P.objects.get(pk=prod.pk).stock_quantity))
o1, o2 = fresh_order(customer), fresh_order(customer)
r = bc.post("/admin/orders/order/", {"action": "delete_selected", "_selected_action": [o1.pk, o2.pk], "post": "yes"})
ok("bulk delete works", not Order.objects.filter(pk__in=[o1.pk, o2.pk]).exists(), r.status_code)

print("\n=== OPTIONAL NOTE ON A TRACKING STEP ===")
order = fresh_order(customer)
def post_note(client, stage, text, extra=None):
    page = client.get(f"/admin/orders/order/{order.pk}/change/")
    d = formset_data(page, order, {stage: {"note": text, **(extra or {})}})
    client.post(f"/admin/orders/order/{order.pk}/change/", {"status": order.status, **d})
mail.outbox = []
post_note(sc, "manufacturing", "Delayed 2 days: waiting for a part")
m = to_customer("Shipping Update")
ok("customer is mailed the note", len(m) == 1 and "Delayed 2 days: waiting for a part" in html(m[0]), [x.subject for x in mail.outbox])
cc = Client(); cc.force_login(customer)
page_html = cc.get(reverse("orders:order_track", args=[order.reference])).content.decode()
ok("note is visible on the customer's tracking page", "Delayed 2 days: waiting for a part" in page_html)
mail.outbox = []
post_note(sc, "manufacturing", "Delayed 2 days: waiting for a part")
ok("same note saved again -> no mail", not to_customer(""), [x.subject for x in mail.outbox])
post_note(bc, "manufacturing", "")
ok("removing the note is reported", any("Note removed" in html(x) for x in to_customer("Shipping Update")))
ok("note gone from the tracking page", "waiting for a part" not in cc.get(reverse("orders:order_track", args=[order.reference])).content.decode())
mail.outbox = []
post_note(bc, "shipped", "Handed to DHL", {"is_complete": "True"})
ok("note + step completed in one save -> one Shipped mail with the note", len(to_customer("")) == 1 and "Handed to DHL" in html(to_customer("")[0]) and "Shipped" in to_customer("")[0].subject, [x.subject for x in mail.outbox])

print("\n=== BULK CANCEL ACTION ===")
order = fresh_order(customer); mail.outbox = []
r = bc.post("/admin/orders/order/", {"action": "cancel_selected_orders", "_selected_action": [order.pk]})
order.refresh_from_db()
ok("cancelled", order.status == OrderStatus.CANCELLED)
ok("customer emailed about cancellation", len(to_customer("Cancelled")) == 1, [x.subject for x in mail.outbox])

print("\n=== OPT-OUT + GUEST ===")
customer.profile.order_notifications_opt_in = False; customer.profile.save()
order = fresh_order(customer); mail.outbox = []
order.status = OrderStatus.SHIPPED; order.save()
ok("opted-out customer is not mailed", not to_customer("Shipped"))

guest_cart = Cart.objects.create(session_key="cs-guest-session")
add_item_to_cart(guest_cart, Product.objects.filter(is_active=True).first(), quantity=1)
guest = create_order_from_cart(
    guest_cart, user=None, guest_email=CUSTOMER, contact_first_name="Gus", contact_last_name="Guest",
    contact_email=CUSTOMER, contact_phone="0555000333", delivery_street="2 rue Test",
    delivery_city="Sétif", delivery_postal_code="19000", delivery_wilaya="19", payment_method="manual",
)
mail.outbox = []
guest.status = OrderStatus.SHIPPED; guest.save()
ok("guest customer is mailed", len(to_customer("Shipped")) == 1, [x.subject for x in mail.outbox])
print("\nAll customer status-mail checks passed.")
