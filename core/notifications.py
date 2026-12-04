"""
core.notifications

Staff-facing alerts that don't belong to one app: a customer registering or
changing their details, a customer adding to their cart, and a seller
acting on an order (so the admin always knows). All best-effort and
off-thread -- see core.emails.run_in_background.
"""

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse

from core.emails import (
    admin_order_url, run_in_background, send_admin_email, send_staff_email,
)

CART_ALERT_THROTTLE_SECONDS = 15 * 60
# Add/remove on the heart icon is easy to spam; moves to the cart are rare and
# always sent.
WISHLIST_ALERT_THROTTLE_SECONDS = 2 * 60

WISHLIST_EVENT_LABELS = {
    "added": "Added to Wishlist",
    "removed": "Removed from Wishlist",
    "moved": "Moved from Wishlist to Cart",
}


def _customer_ctx(user):
    return {
        "customer_name": user.get_full_name() or user.get_username(),
        "customer_email": user.email,
        "customer_url": f"{settings.SITE_URL}{reverse('admin:auth_user_change', args=[user.pk])}",
    }


def notify_customer_registered(user):
    run_in_background(
        send_admin_email,
        subject=f"New Customer — {user.get_full_name() or user.get_username()}",
        template_name="customer_registered_admin",
        context={**_customer_ctx(user), "user": user},
        reply_to=user.email or None,
    )


def notify_customer_updated(user, section, changes):
    """`changes` is a list of (label, old, new); nothing is sent if it is empty."""
    if not changes:
        return
    run_in_background(
        send_admin_email,
        subject=f"Customer Updated — {user.get_full_name() or user.get_username()}",
        template_name="customer_updated_admin",
        context={
            **_customer_ctx(user), "section": section,
            "changes": [
                {"label": label, "old": old if old not in (None, "") else "—",
                 "new": new if new not in (None, "") else "—"}
                for label, old, new in changes
            ],
        },
        reply_to=user.email or None,
    )


def notify_cart_item_added(request, item):
    """
    Admin + seller alert when something lands in a cart. Throttled per
    (customer-or-session, product) so repeated clicks/quantity bumps don't
    flood the inboxes.
    """
    user = request.user if request.user.is_authenticated else None
    who = f"user:{user.pk}" if user else f"session:{request.session.session_key or 'anon'}"
    if not cache.add(f"cart-alert:{who}:{item.product_id}", 1, CART_ALERT_THROTTLE_SECONDS):
        return

    cart = item.cart
    ctx = {
        "item": item,
        "is_guest": user is None,
        "cart_items": list(cart.items.select_related("product")),
        "cart_subtotal": cart.subtotal,
        "cart_admin_url": f"{settings.SITE_URL}{reverse('admin:cart_cart_change', args=[cart.pk])}",
        **(_customer_ctx(user) if user else {
            "customer_name": "Guest visitor", "customer_email": "", "customer_url": "",
        }),
    }
    run_in_background(
        send_staff_email,
        subject=f"Added to Cart — {item.product.name}",
        template_name="cart_item_added_staff",
        context=ctx,
        reply_to=user.email if user and user.email else None,
    )


def notify_seller_order_action(order, user, summary, previous_status=None):
    """A seller changed something on an order: tell the admin, with the quick link."""
    run_in_background(
        send_admin_email,
        subject=f"Order {order.reference} updated by {user.get_full_name() or user.get_username()}",
        template_name="order_seller_action_admin",
        context={
            "order": order,
            "seller": user,
            "seller_name": user.get_full_name() or user.get_username(),
            "summary": summary,
            "previous_status": previous_status,
            "admin_order_url": admin_order_url(order),
        },
    )


def notify_wishlist_event(request, event, products, cart=None, wishlist=None):
    """
    Admin + seller alert for a wishlist action: `event` is "added", "removed"
    or "moved" (wishlist -> cart, one or many `products`). Add/remove alerts
    are throttled per (customer-or-session, product, event); moves are not.
    `cart` is passed for "moved" so the mail shows what the cart now holds.
    """
    products = list(products)
    if not products:
        return
    user = request.user if request.user.is_authenticated else None
    who = f"user:{user.pk}" if user else f"session:{request.session.session_key or 'anon'}"
    if event in ("added", "removed"):
        if not cache.add(
            f"wishlist-alert:{who}:{event}:{products[0].pk}", 1, WISHLIST_ALERT_THROTTLE_SECONDS
        ):
            return

    label = WISHLIST_EVENT_LABELS[event]
    names = products[0].name if len(products) == 1 else f"{len(products)} items"
    ctx = {
        "event": event,
        "event_label": label,
        "products": products,
        "is_guest": user is None,
        "cart_items": list(cart.items.select_related("product")) if cart else [],
        "cart_subtotal": cart.subtotal if cart else None,
        "cart_admin_url": (
            f"{settings.SITE_URL}{reverse('admin:cart_cart_change', args=[cart.pk])}" if cart else ""
        ),
        "wishlist_admin_url": (
            f"{settings.SITE_URL}{reverse('admin:catalog_wishlist_change', args=[wishlist.pk])}" if wishlist else ""
        ),
        **(_customer_ctx(user) if user else {
            "customer_name": "Guest visitor", "customer_email": "", "customer_url": "",
        }),
    }
    run_in_background(
        send_staff_email,
        subject=f"{label} — {names}",
        template_name="wishlist_event_staff",
        context=ctx,
        reply_to=user.email if user and user.email else None,
    )


REVIEW_EVENT_LABELS = {
    "posted": "New Rating",
    "updated": "Rating Changed",
    "removed": "Rating Removed",
}


def notify_review_event(user, product, event, review, changes=None):
    """
    Admin + seller alert for a customer's rating: `event` is "posted",
    "updated" (with `changes`, a list of (label, old, new); nothing is sent
    if it is empty) or "removed". `review` is the saved review, or the
    pre-delete snapshot for "removed". Customer/product-level aggregates are
    re-read so the mail shows the product's new average.
    """
    if event == "updated" and not changes:
        return
    from catalog.models import Product, Review

    fresh = Product.objects.filter(pk=product.pk).first() or product
    label = REVIEW_EVENT_LABELS[event]
    run_in_background(
        send_staff_email,
        subject=f"{label} — {product.name} ({review.rating}★)",
        template_name="review_event_staff",
        context={
            **_customer_ctx(user),
            "event": event,
            "event_label": label,
            "product": product,
            "review": review,
            "is_verified_purchase": review.is_verified_purchase,
            "changes": [
                {"label": l, "old": o if o not in (None, "") else "—", "new": n if n not in (None, "") else "—"}
                for l, o, n in (changes or [])
            ],
            "new_average": fresh.average_rating,
            "new_count": fresh.review_count_cached,
            "product_url": f"{settings.SITE_URL}{reverse('catalog:product_detail', kwargs={'slug': product.slug})}#reviews",
            "review_admin_url": (
                "" if event == "removed" or not review.pk
                else f"{settings.SITE_URL}{reverse('admin:catalog_review_change', args=[review.pk])}"
            ),
        },
        reply_to=user.email or None,
    )
