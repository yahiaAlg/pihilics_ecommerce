from django.apps import AppConfig
from django.db.models.signals import post_migrate


def ensure_commercial_group(sender, **kwargs):
    """
    Creates the limited-access seller group ("Commercial") with only the
    order permissions it needs: view/change orders (the status), view items,
    and manage shipment tracking. No delete, no add, no payment proofs, no
    other models. Idempotent; safe to run on every migrate.
    """
    from django.conf import settings
    from django.contrib.auth.models import Group, Permission

    group, _ = Group.objects.get_or_create(name=settings.SELLER_GROUP_NAME)
    codenames = [
        "view_order", "change_order", "view_orderitem",
        "view_shipmentevent", "add_shipmentevent", "change_shipmentevent",
    ]
    perms = Permission.objects.filter(content_type__app_label="orders", codename__in=codenames)
    group.permissions.add(*perms)  # additive: never strips what an admin granted by hand


class OrdersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "orders"

    def ready(self):
        from . import signals  # noqa: F401  (registers this app's signal receivers)

        post_migrate.connect(ensure_commercial_group, sender=self)
