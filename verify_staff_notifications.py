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

print("\n=== WISHLIST EVENTS ===")
cache.clear()
prods = list(Product.objects.filter(is_active=True)[:2])
ok("have 2 products", len(prods) == 2)
wc = Client()
staff_to = None

def last_wl(part):
    return next((m for m in reversed(mail.outbox) if part in m.subject), None)

mail.outbox = []
wc.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[0].pk})
m = last_wl("Added to Wishlist")
ok("add to wishlist -> staff mail", m is not None, m and m.subject)
ok("goes to admin + sellers", admin_addr in m.to and len(m.to) >= 2, m.to)
ok("mentions product", prods[0].name in html(m))

mail.outbox = []
wc.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[0].pk})
m = last_wl("Removed from Wishlist")
ok("remove from wishlist -> staff mail", m is not None, m and m.subject)

mail.outbox = []
wc.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[0].pk})
ok("re-add within throttle window is not re-sent", last_wl("Added to Wishlist") is None)

mail.outbox = []
r = wc.post(reverse("catalog:wishlist_move_to_cart"), {"product_id": prods[0].pk})
ok("move to cart redirects to cart", r.status_code == 302 and r["Location"] == reverse("cart:cart_detail"), r["Location"])
m = last_wl("Moved from Wishlist to Cart")
ok("move -> staff mail", m is not None, m and m.subject)
ok("move mail lists cart contents", "Cart now holds" in html(m) and prods[0].name in html(m))

mail.outbox = []
wc.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[1].pk})
wc.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[0].pk})
mail.outbox = []
r = wc.post(reverse("catalog:wishlist_move_all_to_cart"))
ok("move all redirects to cart", r["Location"] == reverse("cart:cart_detail"))
m = last_wl("Moved from Wishlist to Cart")
ok("move all -> one mail for all items", m is not None and "2 items" in m.subject, m and m.subject)

print("\n=== RATING EVENTS ===")
cache.clear()
from catalog.models import Review
rp = prods[0]
Review.objects.filter(product=rp, user=user).delete()
rc = Client(); rc.force_login(user)
submit = reverse("catalog:review_submit", kwargs={"slug": rp.slug})
mail.outbox = []
rc.post(submit, {"rating": 4, "title": "Solid", "body": "Great value"})
m = next((x for x in mail.outbox if "New Rating" in x.subject), None)
ok("new rating -> staff mail", m is not None, m and m.subject)
ok("goes to admin + sellers", admin_addr in m.to and len(m.to) >= 2, m.to)
ok("shows stars, title and comment", "4 / 5" in html(m) and "Solid" in html(m) and "Great value" in html(m))
ok("links to review moderation", "/admin/catalog/review/" in html(m))

mail.outbox = []
rc.post(submit, {"rating": 4, "title": "Solid", "body": "Great value"})
ok("resubmitting identical review sends nothing", not any("Rating" in x.subject for x in mail.outbox))

mail.outbox = []
rc.post(submit, {"rating": 2, "title": "Solid", "body": "Broke after a week"})
m = next((x for x in mail.outbox if "Rating Changed" in x.subject), None)
ok("changed rating -> staff mail", m is not None, m and m.subject)
ok("shows old -> new for changed fields only", "Rating" in html(m) and "Comment" in html(m) and "Broke after a week" in html(m) and ">Title<" not in html(m))

mail.outbox = []
rc.post(reverse("catalog:review_delete", kwargs={"slug": rp.slug}))
m = next((x for x in mail.outbox if "Rating Removed" in x.subject), None)
ok("removed rating -> staff mail", m is not None, m and m.subject)
ok("removed mail keeps the withdrawn review text", "Broke after a week" in html(m))

print("\n=== QUICK LINKS OPEN FOR THE COMMERCIAL TEAM ===")
import re
from datetime import timedelta
from django.utils import timezone
from dealers.models import Dealer
cache.clear(); mail.outbox = []
g = Client()
g.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[1].pk})
g.post(reverse("catalog:wishlist_move_to_cart"), {"product_id": prods[1].pk})
g.post(reverse("catalog:wishlist_toggle"), {"product_id": prods[0].pk})
Review.objects.filter(product=rp, user=user).delete()
rc.post(submit, {"rating": 5, "title": "Top", "body": "Love it"})
Client().post("/bookings/test-ride/", {
    "product": prods[0].pk if prods[0].is_motorcycle else Product.objects.filter(product_type="motorcycle", is_active=True).first().pk,
    "dealer": Dealer.objects.filter(is_active=True).first().pk,
    "date": str(timezone.localdate() + timedelta(days=60)), "time_slot": "morning",
    "first_name": "Q", "last_name": "L", "email": "ql@example.com", "phone": "+1",
    "license_number": "L7", "waiver_acknowledged": "on"})
sc = Client(); sc.force_login(seller)
checked = 0
for m in mail.outbox:
    if not any(k in m.subject for k in ("Wishlist", "Rating", "New Test Ride")):
        continue
    links = re.findall(r'href="([^"]*/admin/[^"]*)"', html(m))
    ok("staff mail has an admin quick link: " + m.subject[:50], bool(links), links)
    for link in links:
        path = link.replace(settings.SITE_URL, "")
        r = sc.get(path)
        ok("  seller can open " + path, r.status_code == 200, r.status_code)
        checked += 1
ok("quick links were checked (wishlist x2, cart, review, test ride)", checked >= 5, checked)
from support.models import ContactMessage, ContactDepartment
mail.outbox = []
cm = ContactMessage.objects.create(department=list(ContactDepartment.values)[0], name="QL", email="ql@example.com", subject="hi", message="hello")
m = next((x for x in mail.outbox if "New Contact Message" in x.subject), None)
ok("contact alert has admin quick link, and it opens for the admin", m is not None and f"/admin/support/contactmessage/{cm.pk}/change/" in html(m)
   and bc.get(f"/admin/support/contactmessage/{cm.pk}/change/").status_code == 200)
cm.delete()
ok("order quick link opens for seller", sc.get(f"/admin/orders/order/{order.pk}/change/").status_code == 200)

# cleanup
order.items.all().delete(); order.delete()
for u in (user, seller, boss): u.delete()
print("\nAll staff-notification checks passed.")
