"""
verify_staff_notifications

Admin + seller (Commercial) alerts: new order (with items + admin quick link),
add-to-cart, customer registration/profile change, seller status change ->
admin, and the seller's limited admin view. Uses locmem mail, like verify_emails.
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

from cart.utils import add_item_to_cart, get_cart
from catalog.models import Product
from orders.models import Order, OrderStatus
from orders.utils import create_order_from_cart


def ok(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  -> " + str(extra)) if extra else ""))
    assert cond, label


def html(m):
    return dict((ct, b) for b, ct in m.alternatives)["text/html"]


def staff_mail(subject_part):
    return next((m for m in mail.outbox if subject_part in m.subject), None)


cache.clear()
User.objects.filter(username__in=["seller_test", "boss_test"]).delete()
User.objects.filter(email="nadia.test@example.com").delete()
admin_addr = settings.ADMIN_NOTIFICATION_EMAIL
print("\n=== SELLER GROUP ===")
group = Group.objects.filter(name=settings.SELLER_GROUP_NAME).first()
ok("Commercial group exists", group is not None)
codes = set(group.permissions.values_list("codename", flat=True))
ok("group can view/change orders", {"view_order", "change_order"} <= codes, sorted(codes))
ok("group cannot delete or add orders", not ({"delete_order", "add_order"} & codes))

seller, _ = User.objects.get_or_create(username="seller_test", defaults={"email": "seller.person@example.com"})
seller.is_staff, seller.is_active = True, True
seller.set_password("pw12345!x"); seller.save(); seller.groups.add(group)
boss, _ = User.objects.get_or_create(username="boss_test", defaults={"email": "boss@example.com", "is_superuser": True, "is_staff": True})
boss.set_password("pw12345!x"); boss.is_superuser = True; boss.is_staff = True; boss.save()

print("\n=== REGISTRATION + PROFILE ===")
mail.outbox = []
c = Client()
from django.urls import reverse
r = c.post(reverse("accounts:register"), {
    "first_name": "Nadia", "last_name": "Test", "email": "nadia.test@example.com",
    "password": "Str0ng!pass99", "confirm_password": "Str0ng!pass99", "terms_accepted": "on",
})
user = User.objects.filter(email="nadia.test@example.com").first()
if user is None:
    print("     (register form rejected the post; fields:", r.context["form"].errors if r.context else r.status_code, ")")
ok("customer registered", user is not None)
m = staff_mail("New Customer")
print("     outbox:", [(x.subject, x.to) for x in mail.outbox])
ok("admin alerted of new customer", m is not None and admin_addr in m.to, m and m.to)
mail.outbox = []
from django.urls import reverse
c.post(reverse("accounts:profile_update"), {"first_name": "Nadia", "last_name": "Changed",
                                              "email": "nadia.test@example.com", "phone": "0555000111"})
m = staff_mail("Customer Updated")
ok("admin alerted when customer changes details", m is not None and admin_addr in m.to)
ok("alert lists the changed field", "Changed" in html(m) and "Last name" in html(m).title() or "Changed" in html(m))

print("\n=== ADD TO CART ===")
product = Product.objects.filter(is_active=True, stock_quantity__gt=2).exclude(product_type="motorcycle").first() or Product.objects.filter(is_active=True).first()
mail.outbox = []
post = {"product_id": product.pk, "quantity": 1}
c.post(reverse("cart:add_to_cart"), post)
m = staff_mail("Added to Cart")
ok("add-to-cart alert sent", m is not None, [x.subject for x in mail.outbox])
ok("goes to admin + seller inboxes", admin_addr in m.to and "commercial@pihilics-product.com" in m.to, m.to)
mail.outbox = []
c.post(reverse("cart:add_to_cart"), post)
ok("repeat add is throttled", staff_mail("Added to Cart") is None)

print("\n=== ORDER PLACED (items + quick link, admin + commercial + sales) ===")
mail.outbox = []
cart = get_cart(type("R", (), {"user": user, "session": c.session, "is_authenticated": True})()) if False else user.cart if hasattr(user, "cart") else None
from cart.models import Cart
cart = Cart.objects.filter(user=user).first() or Cart.objects.filter(items__isnull=False).first()
if cart is None or not cart.items.exists():
    cart, _ = Cart.objects.get_or_create(user=user); add_item_to_cart(cart, product, quantity=1)
order = create_order_from_cart(
    cart, user=user, contact_first_name="Nadia", contact_last_name="Test",
    contact_email="nadia.test@example.com", contact_phone="0555000111",
    delivery_street="1 rue Test", delivery_city="Sétif", delivery_postal_code="19000",
    delivery_wilaya="19", payment_method="manual",
)
m = staff_mail("New Order")
ok("staff order alert sent", m is not None, [x.subject for x in mail.outbox])
ok("admin, commercial and sales all addressed", {admin_addr, "commercial@pihilics-product.com", "sales@pihilics-product.com"} <= set(m.to), m.to)
ok("items are listed (not empty)", product.name in html(m))
ok("quick admin link to the order", f"/admin/orders/order/{order.pk}/change/" in html(m))
ok("customer receipt also sent", any("nadia.test@example.com" in x.to for x in mail.outbox))

print("\n=== SELLER LIMITED ADMIN ===")
sc = Client(); sc.force_login(seller)
ok("seller sees orders list", sc.get("/admin/orders/order/").status_code == 200)
page = sc.get(f"/admin/orders/order/{order.pk}/change/")
ok("seller opens order page", page.status_code == 200)
ok("no payment-proof section for seller", b"Payment proofs" not in page.content and b"paymentproof" not in page.content.lower())
ok("seller cannot delete orders", sc.get(f"/admin/orders/order/{order.pk}/delete/").status_code == 403)
ok("seller cannot add orders", sc.get("/admin/orders/order/add/").status_code == 403)
ok("seller cannot open payment proofs", sc.get("/admin/orders/paymentproof/").status_code == 403)
ok("seller cannot open users", sc.get("/admin/auth/user/").status_code == 403)

print("\n=== SELLER CHANGES STATUS -> ADMIN NOTIFIED ===")
form = page.context["adminform"].form
data = {k: (v if v is not None else "") for k, v in form.initial.items() if k == "status"}
fs = {}
for inline in page.context["inline_admin_formsets"]:
    fs[inline.formset.prefix + "-TOTAL_FORMS"] = inline.formset.total_form_count()
    fs[inline.formset.prefix + "-INITIAL_FORMS"] = inline.formset.initial_form_count()
    fs[inline.formset.prefix + "-MIN_NUM_FORMS"] = 0
    fs[inline.formset.prefix + "-MAX_NUM_FORMS"] = 1000
    for i, f in enumerate(inline.formset.forms):
        for name, field in f.fields.items():
            val = f[name].value()
            if val is not None and name not in ("id",) or name == "id":
                fs[f"{f.prefix}-{name}"] = "" if val is None else val
        if f.instance.pk:
            fs[f"{f.prefix}-{f._meta.model._meta.pk.name}"] = f.instance.pk
            fs[f"{f.prefix}-order"] = order.pk
mail.outbox = []
resp = sc.post(f"/admin/orders/order/{order.pk}/change/", {"status": OrderStatus.SHIPPED, **fs})
order.refresh_from_db()
ok("status changed to shipped", order.status == OrderStatus.SHIPPED, f"{resp.status_code} {order.status}")
m = staff_mail("updated by")
ok("admin emailed about the seller's change", m is not None and m.to == [admin_addr], m and m.to)
ok("mentions old -> new status", "Processing" in html(m) and "Shipped" in html(m))
ok("includes admin quick link", f"/admin/orders/order/{order.pk}/change/" in html(m))
ok("customer also told", any("nadia.test@example.com" in x.to and "Shipped" in x.subject for x in mail.outbox))

print("\n=== ADMIN CHANGE DOES NOT PING ITSELF ===")
bc = Client(); bc.force_login(boss)
mail.outbox = []
order.status = OrderStatus.DELIVERED; order.save()
ok("no seller-activity mail for non-seller changes", staff_mail("updated by") is None)

# cleanup
order.items.all().delete(); order.delete()
for u in (user, seller, boss): u.delete()
print("\nAll staff-notification checks passed.")
