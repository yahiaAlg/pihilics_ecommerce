from django.apps import AppConfig
from django.db.models.signals import post_migrate


def ensure_commercial_group(sender, **kwargs):
    """
    Creates the limited-access seller group ("Commercial") with only what the
    alert emails' quick links need: view/change orders (the status), view
    items, manage shipment tracking, confirm/cancel/complete bookings, and
    read-only access to carts, wishlists and reviews. No delete, no add, no
    payment proofs, no other models. Idempotent; safe to run on every migrate.
    """
    from django.apps import apps as django_apps
    from django.conf import settings
    from django.contrib.auth.management import create_permissions
    from django.contrib.auth.models import Group, Permission
    from django.db.models import Q

    wanted = {
        "orders": [
            "view_order", "change_order", "view_orderitem",
            "view_shipmentevent", "add_shipmentevent", "change_shipmentevent",
        ],
        "bookings": [
            "view_servicebooking", "change_servicebooking",
            "view_testridebooking", "change_testridebooking",
        ],
        "cart": ["view_cart", "view_cartitem"],
        "catalog": ["view_review", "view_wishlist", "view_wishlistitem"],
    }
    # Other apps' permissions may not exist yet when this app's post_migrate fires.
    for label in wanted:
        try:
            create_permissions(django_apps.get_app_config(label), verbosity=0)
        except LookupError:
            pass

    group, _ = Group.objects.get_or_create(name=settings.SELLER_GROUP_NAME)
    query = Q()
    for label, codenames in wanted.items():
        query |= Q(content_type__app_label=label, codename__in=codenames)
    group.permissions.add(*Permission.objects.filter(query))  # additive: never strips what an admin granted by hand


class OrdersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "orders"

    def ready(self):
        from . import signals  # noqa: F401  (registers this app's signal receivers)

        post_migrate.connect(ensure_commercial_group, sender=self)
