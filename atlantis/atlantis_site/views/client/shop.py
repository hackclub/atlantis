from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ... import challenge, weeks
from ...challenge import SaverError
from ...models import Profile, Item, Order, ShopCategory
from ...crypto import format_address
from ...hca import AddressUnavailable
from ..helpers import (
    INT_FIELD_MAX, field_max_length, rate_limit, record_audit, run_in_background, send_slack_dm,
    too_long,
)


def shoppable():
    """Items a shopper can actually see on a shelf.

    Printer rows are Items only so that a claim becomes an ordinary order
    that fulfillment already knows how to post, and reviewer items are paid
    for in review work on the reviewer shop; neither belongs on this page.
    """
    return Item.objects.filter(deleted=False).exclude(kind__in=Item.HIDDEN_KINDS)


def _saver_state(user, item, state=None):
    """(why it can't be bought, which week it would land on) for an item.

    Both empty for a regular item anyone can buy. Being out of the program
    locks nothing here: the whole shop stays open, and the missed-week saver is
    simply how someone gets back in. Not a security check — order_item re-asks
    before taking anyone's pearls. This is so the shelf can grey a saver out
    and name the week instead of letting someone find out by spending a click,
    or a pearl.

    `state` is the user's standing, for a page that has already worked it out.
    """
    if not item.is_saver:
        return "", ""
    try:
        index = challenge.target_week(user, item.kind, state=state)
    except SaverError as err:
        return str(err), ""
    return "", weeks.week_label(index)


def _decorate(user, items, state):
    # Asked once rather than per item: it's the same question for every saver.
    eligible = challenge.loan_eligible(user)
    for item in items:
        item.blocked_reason, item.saver_target = _saver_state(user, item, state)
        # How far below zero this item may take the balance, which the order
        # pop-up uses to offer a loan rather than greying the button out.
        item.loan_limit = (
            challenge.LOAN_MAX_SAVERS * item.cost if eligible and item.is_saver else 0
        )
    return items


@login_required
def shop(request):
    profile = request.user.hackclub_profile
    state = challenge.standing(request.user)
    items = _decorate(request.user, list(ShopCategory.order_items(shoppable())), state)
    return render(request, "atlantis_site/shop.html", {
        "items": items,
        "profile": profile,
        "standing": state,
        "loan_max_savers": challenge.LOAN_MAX_SAVERS,
        "loan_min_hours": challenge.LOAN_MIN_APPROVED_MINUTES // 60,
    })


@login_required
def item_detail(request, item_id):
    item = get_object_or_404(shoppable(), id=item_id)
    profile = request.user.hackclub_profile
    blocked_reason, saver_target = _saver_state(request.user, item)

    return render(request, "atlantis_site/item_detail.html", {
        "item": item,
        "profile": profile,
        "blocked_reason": blocked_reason,
        "saver_target": saver_target,
        "loan_limit": challenge.loan_limit(request.user, item),
    })

@login_required
def order_page(request, item_id):
    return redirect("item_detail", item_id=item_id)

@login_required
@rate_limit("order_item", 2)
def order_item(request, item_id):
    # Ordering happens in the shop's pop-up, so every way this can go wrong
    # sends you back to the shelf with the message rather than to a page you
    # never meant to be on.
    if request.method != "POST":
        return redirect("shop")

    item = get_object_or_404(shoppable(), id=item_id)
    quantity = request.POST.get("quantity", "").strip()
    user_notes = request.POST.get("user_notes", "").strip()

    if not quantity:
        messages.error(request, "Quantity is required.")
        return redirect("shop")
    
    try:
        quantity = int(quantity)
        if quantity <= 0:
            raise ValueError
    except ValueError:
        messages.error(request, "Quantity must be a positive number.")
        return redirect("shop")

    # Stock bounds this for anything limited, but an unlimited item has no
    # ceiling but the column's, and a quantity past it is a DataError out of
    # the driver rather than a sentence about the order.
    if quantity > INT_FIELD_MAX:
        messages.error(request, "That's more than anyone can order at once.")
        return redirect("shop")

    if too_long(user_notes, Order, "user_notes"):
        messages.error(request, f"Order notes too long (max {field_max_length(Order, 'user_notes')} chars).")
        return redirect("shop")

    total_cost = item.cost * quantity

    if item.is_saver:
        return _order_saver(request, item, quantity, total_cost, user_notes)

    # Resolved before the transaction: this calls out to HCA, which has no
    # business happening while row locks are held. An order still goes through
    # if the lookup fails — fulfillment resolves the primary address anyway.
    try:
        address_id = request.user.hackclub_profile.primary_address_id
    except AddressUnavailable:
        address_id = ""

    # An id wider than the column is the same situation as not getting one at
    # all — fulfillment resolves the primary address either way — and a stored
    # prefix would be an id that resolves to nothing.
    if too_long(address_id, Order, "address_id"):
        address_id = ""

    with transaction.atomic():
        item = Item.objects.select_for_update().get(id=item.id)
        profile = Profile.objects.select_for_update().get(user=request.user)

        if not item.unlimited_stock and item.stock <= 0:
            messages.error(request, "This item is out of stock.")
            return redirect("shop")

        if not item.unlimited_stock and quantity > item.stock:
            messages.error(
                request,
                f"Only {item.stock} of this item {'is' if item.stock == 1 else 'are'} left in stock."
            )
            return redirect("shop")

        if profile.layers < total_cost:
            messages.error(
                request,
                "You do not have enough layers to purchase this item."
            )
            return redirect("shop")

        profile.layers -= total_cost
        profile.save()

        if not item.unlimited_stock:
            item.stock -= quantity
            item.save(update_fields=["stock"])

        Order.objects.create(
            owner=request.user,
            item=item,
            quantity=quantity,
            user_notes=user_notes,
            address_id=address_id,
        )

    messages.success(request, f"Successfully ordered {quantity}x {item.name}!")
    return redirect("shop")


def _order_saver(request, item, quantity, total_cost, user_notes):
    """Buy streak savers, which are spent the moment they are paid for.

    Savers are not posted to anyone, so there is nothing for fulfillment to do
    and nothing to hold in an inventory: the hours land on a week here, inside
    the same transaction that takes the pearls. An Order is still written —
    marked fulfilled on the spot — because that is where the shop's audit
    trail, refunds and spend metrics all live, and a purchase that skipped it
    would be invisible to every one of them.
    """
    with transaction.atomic():
        item = Item.objects.select_for_update().get(id=item.id)
        profile = Profile.objects.select_for_update().get(user=request.user)

        if not item.unlimited_stock and quantity > max(item.stock, 0):
            messages.error(
                request,
                "This item is out of stock." if item.stock <= 0
                else f"Only {item.stock} of this item {'is' if item.stock == 1 else 'are'} left in stock.",
            )
            return redirect("shop")

        # Short of pearls, a life preserver can still be bought on a loan: the
        # balance goes negative and later payouts pay it back. The pop-up has
        # to have said so, which is what `loan` confirms, so nobody ends up in
        # debt from a form they didn't read.
        loaned = 0
        if profile.layers < total_cost:
            limit = challenge.loan_limit(request.user, item)
            if not limit:
                messages.error(request, "You do not have enough layers to purchase this item.")
                return redirect("shop")
            if profile.layers - total_cost < -limit:
                messages.error(
                    request,
                    f"A loan can cover at most {challenge.LOAN_MAX_SAVERS} life preservers "
                    "at a time, and this would take you past that.",
                )
                return redirect("shop")
            if request.POST.get("loan") != "1":
                messages.error(request, "Confirm the loan to buy this with pearls you don't have yet.")
                return redirect("shop")
            loaned = total_cost - max(profile.layers, 0)

        # Asked again inside the lock. The shelf greys out a saver with nothing
        # to apply to, but a week can close (or a rescue can land from another
        # tab) between the page rendering and this POST, and paying for an hour
        # that has nowhere to go would be taking pearls for nothing.
        state = challenge.standing(request.user)
        try:
            challenge.target_week(request.user, item.kind, state=state)
        except SaverError as err:
            messages.error(request, str(err))
            return redirect("shop")

        # Buying more missed-week savers than there are missed hours would run
        # out of weeks part way through and roll the whole order back. Saying
        # the number up front is friendlier than refusing the lot afterwards.
        if item.kind == Item.Kind.SAVER_PAST:
            outstanding = state.saver_hours_outstanding
            if quantity > outstanding:
                messages.error(
                    request,
                    f"You only need {outstanding} more saver hour"
                    f"{'s' if outstanding != 1 else ''} to clear every week you've "
                    "missed, so that many is all you can buy.",
                )
                return redirect("shop")

        profile.layers -= total_cost
        profile.save(update_fields=["layers"])

        if not item.unlimited_stock:
            item.stock -= quantity
            item.save(update_fields=["stock"])

        order = Order.objects.create(
            owner=request.user,
            item=item,
            quantity=quantity,
            user_notes=user_notes,
            status=Order.OrderStatus.FULFILLED,
            fulfilled_at=timezone.now(),
            loaned=loaned,
        )

        try:
            applied = challenge.apply_saver(
                request.user, item.kind, hours=quantity, order=order
            )
        except SaverError as err:
            # Nothing has been posted and nothing left the site, so the whole
            # purchase comes back rather than leaving paid-for hours unapplied.
            transaction.set_rollback(True)
            messages.error(request, str(err))
            return redirect("shop")

    weeks_touched = sorted(set(applied))
    named = ", ".join(f"week {index}" for index in weeks_touched)
    record_audit(request, "buy_streak_saver", target=f"Item #{item.id} ({item.name})", metadata={
        "item_id": item.id,
        "kind": item.kind,
        "order_id": order.id,
        "hours": quantity,
        "weeks": weeks_touched,
        "cost": total_cost,
        "loaned": loaned,
        "balance_after": profile.layers,
    })

    state = challenge.standing(request.user)
    if state.eliminated:
        remaining = state.earliest_missed
        messages.success(
            request,
            f"{quantity} saver hour{'s' if quantity != 1 else ''} applied to {named}. "
            f"You're still out until {remaining.label} is covered: "
            f"{remaining.shortfall_hours} more to go.",
        )
    else:
        messages.success(
            request,
            f"{quantity} saver hour{'s' if quantity != 1 else ''} applied to {named}. "
            "Your streak is safe.",
        )

    if loaned:
        messages.info(
            request,
            f"{loaned} pearls of that were a loan. Your balance is {profile.layers}, and your "
            "next payouts will pay it back before anything else can be bought.",
        )

    profile = request.user.hackclub_profile
    if profile.slack_id:
        run_in_background(
            send_slack_dm,
            f"{quantity} streak saver hour{'s' if quantity != 1 else ''} applied to "
            f"{named}. " + (
                "You're back in the program!" if not state.eliminated
                else f"You still need {state.saver_hours_needed} more to get back in."
            ),
            profile.slack_id,
        )

    return redirect("shop")


@login_required
@require_POST
@rate_limit("view_own_address", 2, json=True)
def view_own_address(request):
    profile = request.user.hackclub_profile

    try:
        address = format_address(profile.get_address())
    except AddressUnavailable:
        return JsonResponse(
            {"ok": False, "error": "address_unavailable"}, status=503
        )

    if address is None:
        return JsonResponse(
            {"ok": False, "error": "no_address"}, status=404
        )

    return JsonResponse({"ok": True, "address": address})
