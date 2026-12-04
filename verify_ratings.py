"""verify_ratings: star-rating mechanism (one review per user, cache upkeep, moderation, UI)."""
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ["testserver"]
settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
settings.NOTIFY_ASYNC = False
from decimal import Decimal
from django.contrib.auth.models import User
from django.test import Client
from django.test.utils import setup_test_environment
from django.urls import reverse
from catalog.models import Product, Review
setup_test_environment()

def ok(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  -> " + str(extra)) if extra else ""))
    assert cond, label

User.objects.filter(username__in=["rt_a", "rt_b"]).delete()
a = User.objects.create_user("rt_a", "a@example.com", "pw12345!x", first_name="Amina")
b = User.objects.create_user("rt_b", "b@example.com", "pw12345!x", first_name="Bilal")
product = Product.objects.filter(is_active=True, reviews__isnull=True).first()
product.reviews.all().delete(); product.refresh_from_db()
url = reverse("catalog:review_submit", args=[product.slug])
page = reverse("catalog:product_detail", args=[product.slug])
ca, cb = Client(), Client(); ca.force_login(a); cb.force_login(b)

print("\n=== BEFORE ANY RATING ===")
html = ca.get(page).content.decode()
ok("shows 'be the first to rate'", "be the first to rate" in html)
ok("rating form with star picker is visible", 'name="rating"' in html and "star-picker" in html)
ok("anonymous gets a login prompt, not the form", 'name="rating"' not in Client().get(page).content.decode())
r = Client().post(url, {"rating": 5})
ok("anonymous cannot post", r.status_code == 302 and "login" in r["Location"])

print("\n=== POSTING ===")
r = ca.post(url, {"rating": 5})
ok("bare star rating (no text) accepted", Review.objects.filter(product=product, user=a, rating=5).count() == 1)
ok("redirects back to the reviews tab", r["Location"].endswith("#reviews"), r["Location"])
product.refresh_from_db()
ok("cache: 5.00 from 1 review", product.rating_cached == Decimal("5.00") and product.review_count_cached == 1,
   (product.rating_cached, product.review_count_cached))
cb.post(url, {"rating": 3, "title": "Okay", "body": "Does the job."})
product.refresh_from_db()
ok("cache: 4.00 from 2 reviews", product.rating_cached == Decimal("4.00") and product.review_count_cached == 2)
html = ca.get(page).content.decode()
ok("header shows average and count", "4.0 (2 reviews)" in html, "4.0 (2 reviews)" in html)
ok("own review is marked and prefilled", "Your review" in html and "checked" in html)

print("\n=== ONE REVIEW PER CUSTOMER ===")
ca.post(url, {"rating": 1, "title": "Changed my mind"})
ok("re-posting edits instead of duplicating", Review.objects.filter(product=product, user=a).count() == 1)
product.refresh_from_db()
ok("cache follows the edit (1+3)/2 = 2.00", product.rating_cached == Decimal("2.00"), product.rating_cached)

print("\n=== VALIDATION ===")
n = Review.objects.count()
for bad in ({}, {"rating": 0}, {"rating": 6}, {"rating": "x"}):
    cb.post(url, bad)
ok("missing/out-of-range ratings rejected", Review.objects.count() == n)
product.refresh_from_db()
ok("rejected posts leave the average alone", product.rating_cached == Decimal("2.00"))
ok("GET does not create anything", cb.get(url).status_code == 302 and Review.objects.count() == n)

print("\n=== MODERATION + DELETE ===")
rev = Review.objects.get(product=product, user=b)
rev.is_approved = False; rev.save()
product.refresh_from_db()
ok("hiding a review removes it from the score", product.rating_cached == Decimal("1.00") and product.review_count_cached == 1)
ok("hidden review not shown", "Does the job." not in ca.get(page).content.decode())
rev.is_approved = True; rev.save()
cb.post(reverse("catalog:review_delete", args=[product.slug]))
product.refresh_from_db()
ok("customer can remove own review", not Review.objects.filter(product=product, user=b).exists()
   and product.review_count_cached == 1)
ca.post(reverse("catalog:review_delete", args=[product.slug]))
product.refresh_from_db()
ok("no reviews -> back to zero", product.review_count_cached == 0 and product.rating_cached == 0)
ok("GET on delete is refused", ca.get(reverse("catalog:review_delete", args=[product.slug])).status_code == 405)

print("\n=== OTHER PAGES ===")
ok("shop listing renders", Client().get(reverse("catalog:shop")).status_code == 200 if "catalog:shop" else True)
ok("home renders", Client().get("/").status_code == 200)

for u in (a, b): u.delete()
print("\nAll rating checks passed.")
