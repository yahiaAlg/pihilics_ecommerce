"""
orders.admin

Spec's Order management admin section ("view/filter/update status,
refunds"). BR-ORD-02 ("Orders are immutable except for `status` and their
associated ShipmentEvent records") is enforced directly in the admin: every
Order field except `status` is read-only, orders can't be created here
(they only ever come from Checkout — orders.views module docstring) or
deleted, and `OrderItem` rows are a read-only inline. `ShipmentEvent` is
the one related record Store Admins actively author, to drive the Order
Tracking page.

The "refunds" ask has no separate refund/payment-gateway model in the
spec's data model (Chapter 8) or scope (Chapter 4 lists payment processing
under Out of Scope integrations), so it's realized as the one refund-like
action the data model does support: cancelling an order. The
`cancel_selected_orders` action below saves each Order individually
(rather than a bulk `.update()`) specifically so `orders.signals.
restore_stock_on_cancellation` fires per row, same as any other status
change into CANCELLED (BR-ORD-03).

PaymentProofAdmin is the human half of the BaridiMob settlement flow.
Because there is no gateway to ask, "has this customer paid?" is a
question only a person comparing an uploaded receipt against the real
account statement can answer, so this admin is where that answer gets
recorded. Its two actions save each row individually for the same reason
the cancel action does: `orders.signals.apply_payment_proof_effects` is
what actually advances the order's payment_state and emails the customer,
and a bulk `.update()` would skip it, silently leaving customers waiting
on an email that was never sent.
"""

from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone
from django.utils.html import format_html

from core.emails import is_seller
from core.notifications import notify_seller_order_action

from .models import (
    Order,
    OrderItem,
    OrderStatus,
    PaymentProof,
    PaymentProofStatus,
    ShipmentEvent,
    ShipmentStage,
    latest_reached_event,
)

ORDER_READONLY_FIELDS = (
    "reference", "user", "guest_email", "guest_name", "guest_phone",
    "contact_first_name", "contact_last_name", "contact_email", "contact_phone",
    "delivery_street", "delivery_city", "delivery_postal_code", "delivery_wilaya", "delivery_method",
    "payment_method", "save_payment_method", "payment_state",
    "chargily_checkout_id", "chargily_checkout_url",
    "subtotal", "shipping_cost", "vat_amount", "discount_amount", "total",
    "promo_code", "financing_plan", "insurance_tier",
    "placed_at", "updated_at", "cancelled_at",
)


class OrderItemInline(admin.TabularInline):
    """Read-only: BR-ORD-01 snapshots are write-once at Checkout, never edited after."""

    model = OrderItem
    extra = 0
    can_delete = False
    fields = ("product", "product_name_snapshot", "unit_price_snapshot", "quantity", "line_total", "selected_options_snapshot")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


STAGE_TO_STATUS = {
    ShipmentStage.ORDER_PLACED: OrderStatus.PROCESSING,
    ShipmentStage.MANUFACTURING: OrderStatus.PROCESSING,
    ShipmentStage.QUALITY_CHECK: OrderStatus.PROCESSING,
    ShipmentStage.SHIPPED: OrderStatus.SHIPPED,
    ShipmentStage.OUT_FOR_DELIVERY: OrderStatus.SHIPPED,
    ShipmentStage.DELIVERED: OrderStatus.DELIVERED,
}


class ShipmentEventInline(admin.TabularInline):
    model = ShipmentEvent
    extra = 0
    fields = ("stage", "carrier", "tracking_number", "note", "occurred_at", "is_complete", "sort_order")


def proof_file_link(obj):
    """Opens the uploaded receipt in a new tab — the one thing a reviewer always needs."""
    if not obj.file:
        return "—"
    return format_html(
        '<a href="{}" target="_blank" rel="noopener">{}</a>',
        obj.file.url, obj.original_filename or "Open file",
    )


class PaymentProofInline(admin.TabularInline):
    """
    Every proof this order has ever had, newest first, including rejected
    attempts — the history is the audit trail for a transfer that was
    argued about, so it's shown in full rather than only the live one.

    `status` and `review_note` are the only editable fields: changing them
    is exactly the review decision, and saving fires the signal that
    advances the order and emails the customer. Adding a proof by hand is
    disabled — proofs come from the customer, and a fabricated one would
    email them a confirmation for a payment they never made.
    """

    model = PaymentProof
    extra = 0
    can_delete = False
    fields = ("file_link", "amount_declared", "transaction_reference", "sender_note",
              "status", "review_note", "reviewed_by", "uploaded_at")
    readonly_fields = ("file_link", "amount_declared", "transaction_reference",
                       "sender_note", "reviewed_by", "uploaded_at")

    @admin.display(description="Proof")
    def file_link(self, obj):
        return proof_file_link(obj)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("reference", "contact_name", "status", "payment_state", "total", "delivery_wilaya", "placed_at")
    list_filter = ("status", "payment_state", "delivery_method", "payment_method", "delivery_wilaya")
    search_fields = ("reference", "contact_email", "contact_first_name", "contact_last_name", "guest_email", "guest_name")
    readonly_fields = ORDER_READONLY_FIELDS
    fieldsets = (
        ("Order", {"fields": ("reference", "status", "placed_at", "updated_at", "cancelled_at")}),
        ("Customer", {"fields": (
            "user", "guest_email", "guest_name", "guest_phone",
            "contact_first_name", "contact_last_name", "contact_email", "contact_phone",
        )}),
        ("Delivery", {"fields": ("delivery_street", "delivery_city", "delivery_postal_code", "delivery_wilaya", "delivery_method")}),
        ("Payment", {
            "fields": (
                "payment_method", "payment_state", "save_payment_method",
                "chargily_checkout_id", "chargily_checkout_url",
                "financing_plan", "insurance_tier",
            ),
            "description": "Payment state is never edited here directly — for BaridiMob it's "
                           "advanced by confirming/rejecting a proof below, and for CIB/Edahabia "
                           "it's advanced by Chargily's own webhook the moment the customer pays "
                           "(or the checkout fails/expires). The customer is emailed automatically "
                           "either way.",
        }),
        ("Pricing (BR-CHK-06 snapshot)", {"fields": ("subtotal", "discount_amount", "shipping_cost", "vat_amount", "total", "promo_code")}),
    )
    inlines = [OrderItemInline, ShipmentEventInline, PaymentProofInline]
    actions = ["cancel_selected_orders"]
    date_hierarchy = "placed_at"

    # Fields a seller (Commercial group) never needs: gateway internals.
    SELLER_HIDDEN_FIELDS = {"chargily_checkout_id", "chargily_checkout_url"}

    @admin.display(description="Customer")
    def contact_name(self, obj):
        return f"{obj.contact_first_name} {obj.contact_last_name}"

    def has_add_permission(self, request):
        # Orders are only ever created, complete, through Checkout (BR-ORD-01/02).
        return False

    def has_delete_permission(self, request, obj=None):
        # Only a superuser (the store admin) may permanently delete an order
        # (its items, tracking and payment proofs go with it). Commercial
        # staff can cancel but never delete.
        return request.user.is_superuser

    # -- seller (commercial) limited view ---------------------------------

    def get_inlines(self, request, obj):
        inlines = super().get_inlines(request, obj)
        if is_seller(request.user):
            # Payment-proof review is a finance decision: admin only.
            return [inline for inline in inlines if inline is not PaymentProofInline]
        return inlines

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not is_seller(request.user):
            return fieldsets
        limited = []
        for name, options in fieldsets:
            fields = tuple(f for f in options["fields"] if f not in self.SELLER_HIDDEN_FIELDS)
            if fields:
                limited.append((name, {**options, "fields": fields}))
        return limited

    # -- admin is told whenever a seller acts on an order -------------------

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and is_seller(request.user) and "status" in form.changed_data:
            previous = form.initial.get("status")
            notify_seller_order_action(
                obj, request.user,
                f"Status changed from {OrderStatus(previous).label if previous else '—'} "
                f"to {obj.get_status_display()}.",
                previous_status=previous,
            )

    def save_formset(self, request, form, formset, change):
        # Snapshot the "before" of every tracking row *before* super() saves
        # the form and overwrites the instances with the new values.
        if formset.model is ShipmentEvent:
            before = {
                sub.instance.pk: dict(sub.initial)
                for sub in formset.forms if sub.instance.pk
            }
        if formset.model is ShipmentEvent:
            # Un-ticking a step means it has not happened: drop its date too
            # (unless the date was edited in the same submit), otherwise the
            # date alone would keep it "reached".
            for sub in formset.forms:
                cd = getattr(sub, "cleaned_data", None)
                if (cd and sub.instance.pk and not cd.get("DELETE") and "is_complete" in sub.changed_data
                        and not cd.get("is_complete") and "occurred_at" not in sub.changed_data):
                    sub.instance.occurred_at = None
        super().save_formset(request, form, formset, change)
        if formset.model is not ShipmentEvent or not formset.has_changed():
            return
        order = form.instance
        # A step ticked complete without a date happened "now".
        order.shipment_events.filter(is_complete=True, occurred_at__isnull=True).update(occurred_at=timezone.now())
        status_line = self._sync_status_with_tracking(order, form)
        lines = self._tracking_change_lines(formset, before)
        if not lines and not status_line:
            return
        # Customer: told about *every* tracking edit (stage, carrier, tracking
        # number, date/time, completed, order, added/removed rows). If the
        # status changed in this same save, the status mail (sent on commit)
        # carries these lines instead of a second email.
        if getattr(order, "_status_mail_queued", False):
            order._tracking_change_lines = lines
        else:
            from .notifications import send_shipment_update

            transaction.on_commit(lambda: send_shipment_update(order, lines))
        if is_seller(request.user):
            notify_seller_order_action(
                order, request.user,
                "Shipment tracking updated — " + "; ".join(lines + ([status_line] if status_line else [])),
            )

    @staticmethod
    def _sync_status_with_tracking(order, form):
        """
        The order status follows the stage with the latest date/time (ticked or dated up to now)
        (manufacturing / quality check -> Processing, shipped / out for
        delivery -> Shipped, delivered -> Delivered), in both directions, so
        ticking or un-ticking steps keeps the status truthful. Skipped when
        the staff member picked a status by hand in the same submit, and a
        cancelled order is never revived. Saving through order.save() fires
        the normal customer status mail. Returns a description, or "".
        """
        if order.status == OrderStatus.CANCELLED or "status" in form.changed_data:
            return ""
        event = latest_reached_event(order.shipment_events.all())
        latest = event.stage if event else ShipmentStage.ORDER_PLACED
        target = STAGE_TO_STATUS.get(latest, OrderStatus.PROCESSING)
        if target == order.status:
            return ""
        order.status = target
        order.save(update_fields=["status", "updated_at"])
        return f"Order status set to {order.get_status_display()} (latest stage by date: {ShipmentStage(latest).label})"

    @staticmethod
    def _tracking_change_lines(formset, before):
        """Human-readable list of what really changed in the tracking table (old -> new)."""
        from django.utils import timezone

        stages = dict(ShipmentStage.choices)

        def fmt(field, value):
            if field == "occurred_at":
                if not value:
                    return "—"
                return timezone.localtime(value).strftime("%d %b %Y, %H:%M UTC")
            if field == "is_complete":
                return "Completed" if value else "Pending"
            if field == "stage":
                return stages.get(value, value)
            return str(value) if value not in (None, "") else "—"

        def norm(field, value):
            if field == "occurred_at" and value:
                return value.replace(microsecond=0)
            if field in ("carrier", "tracking_number", "note", "occurred_at"):
                return value or None
            return value

        labels = {
            "stage": "Stage", "carrier": "Carrier", "tracking_number": "Tracking number",
            "note": "Note", "occurred_at": "Date & time", "is_complete": "Status", "sort_order": "Position in timeline",
        }
        lines = []
        for ev in formset.new_objects:
            lines.append(f"Stage added: {ev.get_stage_display()}")
        for ev in formset.deleted_objects:
            lines.append(f"Stage removed: {ev.get_stage_display()}")
        for sub in formset.forms:
            ev = sub.instance
            old = before.get(ev.pk)
            if not old or ev in formset.deleted_objects or not hasattr(sub, "cleaned_data"):
                continue
            name = stages.get(old.get("stage", ev.stage), ev.get_stage_display())
            for field, label in labels.items():
                if field not in sub.cleaned_data:
                    continue
                o, n = norm(field, old.get(field)), norm(field, sub.cleaned_data[field])
                if o != n:
                    if field == "note":  # customers read the message itself, not a diff of it
                        lines.append(f"{name} — Note: {n}" if n else f"{name} — Note removed")
                    else:
                        lines.append(f"{name} — {label}: {fmt(field, o)} → {fmt(field, n)}")
        return lines

    @admin.action(description="Cancel selected orders (restores stock)")
    def cancel_selected_orders(self, request, queryset):
        cancelled = 0
        for order in queryset.exclude(status=OrderStatus.CANCELLED):
            previous = order.status
            order.status = OrderStatus.CANCELLED
            order.save(update_fields=["status", "cancelled_at"])
            cancelled += 1
            if is_seller(request.user):
                notify_seller_order_action(
                    order, request.user, "Order cancelled (stock restored).", previous_status=previous,
                )
        self.message_user(request, f"{cancelled} order(s) cancelled; their stock has been restored.", level=messages.SUCCESS)


@admin.register(PaymentProof)
class PaymentProofAdmin(admin.ModelAdmin):
    """
    The review queue. Defaults to showing pending proofs first so the
    landing view is the work: everything waiting on a human decision.
    """

    list_display = ("order_reference", "status", "amount_declared", "declared_matches_total",
                    "transaction_reference", "file_link", "uploaded_at", "reviewed_by")
    list_filter = ("status", "uploaded_at")
    search_fields = ("order__reference", "order__contact_email", "transaction_reference",
                     "original_filename")
    readonly_fields = ("order", "file_link", "file", "original_filename", "amount_declared",
                       "transaction_reference", "sender_note", "uploaded_at", "reviewed_by",
                       "reviewed_at")
    fieldsets = (
        ("Order", {"fields": ("order", "uploaded_at")}),
        ("What the customer sent", {
            "fields": ("file_link", "file", "original_filename", "amount_declared",
                       "transaction_reference", "sender_note"),
        }),
        ("Decision", {
            "fields": ("status", "review_note", "reviewed_by", "reviewed_at"),
            "description": "Saving a decision emails the customer immediately. A rejection "
                           "sends them the review note verbatim and re-opens uploading, so "
                           "write what they need to fix.",
        }),
    )
    actions = ["confirm_selected_proofs", "reject_selected_proofs"]
    date_hierarchy = "uploaded_at"
    ordering = ("status", "-uploaded_at")  # "confirmed" < "pending" < "rejected" alphabetically

    @admin.display(description="Order", ordering="order__reference")
    def order_reference(self, obj):
        return obj.order.reference

    @admin.display(description="Proof")
    def file_link(self, obj):
        return proof_file_link(obj)

    @admin.display(description="Matches total", boolean=True)
    def declared_matches_total(self, obj):
        """
        The first thing a reviewer checks, surfaced in the list so obvious
        mismatches (wrong amount, partial transfer) can be spotted without
        opening each row. Only a hint — a declared amount is the customer's
        claim, and the bank statement is still the authority.
        """
        if obj.amount_declared is None:
            return None
        return obj.amount_declared == obj.order.total

    def has_add_permission(self, request):
        # Proofs are uploaded by customers (orders.views.order_payment_view).
        return False

    def has_delete_permission(self, request, obj=None):
        # Financial audit trail: a rejected or superseded proof is kept.
        return False

    def save_model(self, request, obj, form, change):
        """Records who made the call, since the customer-facing outcome is attributable to a person."""
        if "status" in getattr(form, "changed_data", []) and obj.status != PaymentProofStatus.PENDING:
            obj.reviewed_by = request.user
        super().save_model(request, obj, form, change)

    def _apply_decision(self, request, queryset, status, verb):
        """
        Shared body for both actions. Saves row by row (never `.update()`)
        so orders.signals.apply_payment_proof_effects fires for each one —
        that signal, not this action, is what advances the order and sends
        the customer's email.
        """
        changed = 0
        for proof in queryset.exclude(status=status):
            proof.status = status
            proof.reviewed_by = request.user
            proof.save()
            changed += 1
        skipped = queryset.count() - changed
        self.message_user(
            request,
            f"{changed} proof(s) {verb}; the customer has been emailed."
            + (f" {skipped} were already {verb}." if skipped else ""),
            level=messages.SUCCESS if changed else messages.WARNING,
        )

    @admin.action(description="Confirm payment (emails the customer)")
    def confirm_selected_proofs(self, request, queryset):
        self._apply_decision(request, queryset, PaymentProofStatus.CONFIRMED, "confirmed")

    @admin.action(description="Reject proof (emails the customer, re-opens upload)")
    def reject_selected_proofs(self, request, queryset):
        """
        Note this rejects without a per-row note — the bulk path is for
        clear-cut cases. Rejecting from the row's own page lets you write
        the note the customer actually receives, which is nearly always
        the kinder route.
        """
        self._apply_decision(request, queryset, PaymentProofStatus.REJECTED, "rejected")
