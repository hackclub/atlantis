import os
from unittest.mock import patch

from django.urls import reverse

from ..hca import IdentityUnavailable
from ..views.admin import shop as admin_shop
from ..models import AuditLog, Item, Order, ShopCategory
from .base import BaseTestCase, grant_perms, make_user, message_texts, shop_items

ADDRESS = {
	"id": "adr_1",
	"first_name": "Test",
	"last_name": "Person",
	"line_1": "15 Falls Rd",
	"city": "Shelburne",
	"state": "VT",
	"postal_code": "05482",
	"country": "US",
	"primary": True,
}

# What HCA hands back for the buyer: the parcel's address plus the name, email
# and phone number the fulfillment dash shows above it.
USERINFO = {
	"name": "Test Person",
	"email": "test.person@example.com",
	"phone_number": "+15555550123",
	"addresses": [ADDRESS],
}


class ShopAdminAccessTests(BaseTestCase):
	def test_fulfillment_perm_required(self):
		item = Item.objects.create(name="Thing", description="x", cost=1)
		urls = [
			reverse("shop_dash"),
			reverse("fulfillment_dash"),
		]
		for user in (make_user("pleb"), grant_perms(make_user("t1_only"), "t1_review")):
			self.client.force_login(user)
			for url in urls:
				with self.subTest(user=user.username, url=url):
					self.assertEqual(self.client.get(url).status_code, 302)

	def test_fulfillment_and_organizer_allowed(self):
		for codename in ("fulfillment", "organizer"):
			user = grant_perms(make_user(f"user_{codename}"), codename)
			self.client.force_login(user)
			with self.subTest(perm=codename):
				self.assertEqual(self.client.get(reverse("shop_dash")).status_code, 200)
				self.assertEqual(self.client.get(reverse("fulfillment_dash")).status_code, 200)


class ShopDashTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("shopadmin"), "fulfillment")
		self.client.force_login(self.admin)

	def test_lists_all_items_including_deleted(self):
		active = Item.objects.create(name="Active", description="x", cost=1)
		deleted = Item.objects.create(name="Deleted", description="x", cost=1, deleted=True)
		response = self.client.get(reverse("shop_dash"))
		self.assertEqual(list(response.context["items"]), [active, deleted])

	def test_lists_categories_in_saved_order(self):
		ShopCategory.objects.create(name="Tools", sort_order=2)
		ShopCategory.objects.create(name="Filament", sort_order=1)
		response = self.client.get(reverse("shop_dash"))
		self.assertEqual(
			[c.name for c in response.context["categories"]], ["Filament", "Tools"]
		)

	def test_categories_flag_whether_an_active_item_uses_them(self):
		Item.objects.create(name="A", description="x", cost=1, category="Tools")
		Item.objects.create(name="B", description="x", cost=1, category="Gone", deleted=True)
		ShopCategory.objects.create(name="Tools", sort_order=1)
		ShopCategory.objects.create(name="Gone", sort_order=2)
		response = self.client.get(reverse("shop_dash"))
		self.assertEqual(
			{c.name: c.in_use for c in response.context["categories"]},
			{"Tools": True, "Gone": False},
		)


class ReorderCategoriesTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("shopadmin"), "fulfillment")
		self.client.force_login(self.admin)
		for position, name in enumerate(("Filament", "Prints", "Tools"), start=1):
			ShopCategory.objects.create(name=name, sort_order=position)

	def _order(self):
		return [c.name for c in ShopCategory.objects.all()]

	def _reorder(self, names):
		return self.client.post(reverse("reorder_categories"), {"category": names})

	def test_saves_new_order(self):
		self._reorder(["Tools", "Filament", "Prints"])
		self.assertEqual(self._order(), ["Tools", "Filament", "Prints"])
		self.assertEqual(
			list(ShopCategory.objects.values_list("sort_order", flat=True).order_by("sort_order")),
			[1, 2, 3],
		)
		self.assertTrue(AuditLog.objects.filter(action="reorder_shop_categories").exists())

	def test_partial_list_rejected(self):
		response = self._reorder(["Tools", "Filament"])
		self.assertEqual(self._order(), ["Filament", "Prints", "Tools"])
		self.assertTrue(message_texts(response))

	def test_unknown_category_rejected(self):
		self._reorder(["Tools", "Filament", "Prints", "Ghost"])
		self.assertEqual(self._order(), ["Filament", "Prints", "Tools"])

	def test_duplicate_category_rejected(self):
		self._reorder(["Tools", "Tools", "Filament"])
		self.assertEqual(self._order(), ["Filament", "Prints", "Tools"])

	def test_get_not_allowed(self):
		self.assertEqual(self.client.get(reverse("reorder_categories")).status_code, 405)

	def test_perm_required(self):
		self.client.force_login(make_user("pleb"))
		self._reorder(["Tools", "Filament", "Prints"])
		self.assertEqual(self._order(), ["Filament", "Prints", "Tools"])


class CreateItemTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("shopadmin"), "fulfillment")
		self.client.force_login(self.admin)

	def _create(self, **overrides):
		data = {
			"name": "Filament",
			"description": "1kg PLA",
			"cost": "30",
			"imageUrl": "https://example.com/item.png",
			"category": "Materials",
		}
		data.update(overrides)
		return self.client.post(reverse("create_item"), data)

	def test_creates_item(self):
		self._create()
		item = shop_items().get()
		self.assertEqual(item.name, "Filament")
		self.assertEqual(item.cost, 30)
		self.assertEqual(item.category, "Materials")
		self.assertTrue(AuditLog.objects.filter(action="create_item").exists())

	def test_blank_category_defaults_to_other(self):
		self._create(category="")
		self.assertEqual(shop_items().get().category, "Other")

	def test_new_category_gets_a_slot_at_the_end(self):
		ShopCategory.objects.create(name="Tools", sort_order=4)
		self._create(category="Materials")
		self.assertEqual(
			[(c.name, c.sort_order) for c in ShopCategory.objects.all()],
			[("Tools", 4), ("Materials", 5)],
		)

	def test_existing_category_keeps_its_slot(self):
		ShopCategory.objects.create(name="Materials", sort_order=2)
		self._create()
		self.assertEqual(ShopCategory.objects.get(name="Materials").sort_order, 2)

	def test_rejected_item_registers_no_category(self):
		self._create(cost="cheap", category="Materials")
		self.assertFalse(ShopCategory.objects.exists())

	def test_required_fields(self):
		for field in ("name", "description", "cost", "imageUrl"):
			with self.subTest(field=field):
				self._create(**{field: ""})
				self.assertEqual(shop_items().count(), 0)

	def test_non_integer_cost_rejected(self):
		self._create(cost="cheap")
		self.assertEqual(shop_items().count(), 0)

	def test_invalid_image_url_rejected(self):
		self.image_url_mocks["shop"].return_value = False
		self._create()
		self.assertEqual(shop_items().count(), 0)

	def test_stock_defaults_to_unlimited(self):
		self._create()
		self.assertEqual(shop_items().get().stock, -1)

	def test_stock_value_respected(self):
		self._create(stock="5")
		self.assertEqual(shop_items().get().stock, 5)

	def test_invalid_stock_rejected(self):
		for value in ("abc", "-2", "1.5"):
			with self.subTest(value=value):
				self._create(stock=value)
				self.assertEqual(shop_items().count(), 0)


class EditItemTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("shopadmin"), "fulfillment")
		self.client.force_login(self.admin)
		self.item = Item.objects.create(
			name="Old", description="old desc", cost=10,
			imageUrl="https://example.com/old.png", category="Old",
		)

	def _edit(self, **overrides):
		data = {
			"name": "New",
			"description": "new desc",
			"cost": "20",
			"imageUrl": "https://example.com/new.png",
			"category": "New",
		}
		data.update(overrides)
		return self.client.post(reverse("edit_item", args=[self.item.id]), data)

	def test_edits_item_and_records_audit(self):
		self._edit()
		self.item.refresh_from_db()
		self.assertEqual(self.item.name, "New")
		self.assertEqual(self.item.cost, 20)

		log = AuditLog.objects.get(action="edit_item")
		self.assertEqual(log.metadata["previous"]["name"], "Old")
		self.assertEqual(log.metadata["new"]["name"], "New")

	def test_validation_failures_leave_item_unchanged(self):
		for overrides in ({"name": ""}, {"description": ""}, {"cost": ""}, {"cost": "abc"}):
			with self.subTest(**overrides):
				self._edit(**overrides)
				self.item.refresh_from_db()
				self.assertEqual(self.item.name, "Old")

	def test_edit_updates_stock(self):
		self._edit(stock="7")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 7)

	def test_edit_blank_stock_defaults_to_unlimited(self):
		self.item.stock = 4
		self.item.save(update_fields=["stock"])
		self._edit(stock="")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, -1)

	def test_edit_invalid_stock_leaves_item_unchanged(self):
		self.item.stock = 4
		self.item.save(update_fields=["stock"])
		self._edit(stock="-2")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 4)

	def test_unknown_item_404(self):
		response = self.client.post(reverse("edit_item", args=[9999]), {})
		self.assertEqual(response.status_code, 404)


class DeleteItemTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("shopadmin"), "fulfillment")
		self.client.force_login(self.admin)
		self.item = Item.objects.create(name="Doomed", description="x", cost=1)

	def test_soft_deletes(self):
		self.client.post(reverse("delete_item", args=[self.item.id]))
		self.item.refresh_from_db()
		self.assertTrue(self.item.deleted)
		self.assertTrue(AuditLog.objects.filter(action="delete_item").exists())

	def test_get_not_allowed(self):
		response = self.client.get(reverse("delete_item", args=[self.item.id]))
		self.assertEqual(response.status_code, 405)
		self.item.refresh_from_db()
		self.assertFalse(self.item.deleted)


class FulfillmentDashTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("fulfiller"), "fulfillment")
		self.client.force_login(self.admin)
		self.buyer = make_user("buyer")
		self.item = Item.objects.create(name="Thing", description="x", cost=5)

	def test_orders_split_by_status(self):
		pending = Order.objects.create(owner=self.buyer, item=self.item)
		fulfilled = Order.objects.create(
			owner=self.buyer, item=self.item, status=Order.OrderStatus.FULFILLED
		)
		response = self.client.get(reverse("fulfillment_dash"))
		self.assertEqual(list(response.context["pending_orders"]), [pending])
		self.assertEqual(list(response.context["other_orders"]), [fulfilled])

	def test_pending_is_oldest_first(self):
		first = Order.objects.create(owner=self.buyer, item=self.item)
		second = Order.objects.create(owner=self.buyer, item=self.item)
		response = self.client.get(reverse("fulfillment_dash"))
		self.assertEqual(response.context["pending_orders"], [first, second])

	def test_search_narrows_both_tables(self):
		other_item = Item.objects.create(name="Widget", description="x", cost=5)
		match = Order.objects.create(owner=self.buyer, item=other_item)
		Order.objects.create(owner=self.buyer, item=self.item)
		response = self.client.get(reverse("fulfillment_dash"), {"q": "widg"})
		self.assertEqual(response.context["pending_orders"], [match])
		response = self.client.get(reverse("fulfillment_dash"), {"q": f"#{match.id}"})
		self.assertEqual(response.context["pending_orders"], [match])

	def test_status_tab_filters_decided_orders(self):
		Order.objects.create(owner=self.buyer, item=self.item, status=Order.OrderStatus.FULFILLED)
		denied = Order.objects.create(owner=self.buyer, item=self.item, status=Order.OrderStatus.DENIED)
		response = self.client.get(reverse("fulfillment_dash"), {"status": "D"})
		self.assertEqual(list(response.context["other_page"]), [denied])
		counts = {o["label"]: o["count"] for o in response.context["filter_options"]}
		self.assertEqual(counts, {"All": 2, "Fulfilled": 1, "Denied": 1, "Refunded": 0})

	def test_renders_every_kind_of_row(self):
		printer = Item.objects.create(name="Printer", description="x", cost=0, kind=Item.Kind.PRINTER, printer_key="t:p")
		Order.objects.create(owner=self.buyer, item=printer, user_notes="leave at door", admin_notes="from T1")
		for status in Order.OrderStatus.values:
			Order.objects.create(owner=self.buyer, item=self.item, status=status, refunded=status == "R")
		response = self.client.get(reverse("fulfillment_dash"))
		self.assertContains(response, "printer claim")
		self.assertContains(response, "leave at door")
		self.assertContains(response, "Refunded, locked")

	def test_reviewer_shop_row_is_priced_in_reviews(self):
		grant = Item.objects.create(
			name="$10 Snack Grant", description="x", cost=0,
			kind=Item.Kind.REVIEWER, t1_reviews_cost=65, t2_reviews_cost=25,
		)
		Order.objects.create(owner=self.buyer, item=grant, cost=65, review_currency=Item.ReviewCurrency.T1_REVIEWS)
		response = self.client.get(reverse("fulfillment_dash"))
		self.assertContains(response, "reviewer shop")
		self.assertContains(response, "65 T1 reviews")

	def test_status_change_returns_to_the_same_view(self):
		order = Order.objects.create(owner=self.buyer, item=self.item)
		back = reverse("fulfillment_dash") + "?status=F&page=2"
		response = self.client.post(
			reverse("update_order_status", args=[order.id]), {"action": "fulfilled", "next": back}
		)
		self.assertRedirects(response, back, fetch_redirect_response=False)

	def test_status_change_ignores_an_offsite_next(self):
		order = Order.objects.create(owner=self.buyer, item=self.item)
		response = self.client.post(
			reverse("update_order_status", args=[order.id]),
			{"action": "fulfilled", "next": "https://evil.example/"},
		)
		self.assertRedirects(response, reverse("fulfillment_dash"), fetch_redirect_response=False)


class UpdateOrderStatusTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("fulfiller"), "fulfillment")
		self.client.force_login(self.admin)
		self.buyer = make_user("buyer", slack_id="U0BUYER", layers=0)
		self.item = Item.objects.create(name="Thing", description="x", cost=25)
		self.order = Order.objects.create(owner=self.buyer, item=self.item, quantity=2)

	def _update(self, action, order=None):
		order = order or self.order
		return self.client.post(
			reverse("update_order_status", args=[order.id]), {"action": action}
		)

	def _buyer_layers(self):
		self.buyer.hackclub_profile.refresh_from_db()
		return self.buyer.hackclub_profile.layers

	def test_fulfill_order(self):
		self._update("fulfilled")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.FULFILLED)
		self.assertEqual(self.order.fulfiller, self.admin)
		self.assertIsNotNone(self.order.fulfilled_at)
		self.assertTrue(AuditLog.objects.filter(action="update_order_status").exists())
		self.slack_dm_mocks["shop"].assert_called_once()

	def test_fulfill_sends_tracking_number_in_a_code_block(self):
		self.client.post(
			reverse("update_order_status", args=[self.order.id]),
			{"action": "fulfilled", "tracking_number": "  1Z999 <ups> & co  "},
		)
		self.order.refresh_from_db()
		self.assertEqual(self.order.tracking_number, "1Z999 <ups> & co")
		dm = self.slack_dm_mocks["shop"].call_args.args[0]
		self.assertIn("```1Z999 &lt;ups&gt; &amp; co```", dm)

	def test_fulfill_without_tracking_number_sends_no_code_block(self):
		self._update("fulfilled")
		self.assertNotIn("```", self.slack_dm_mocks["shop"].call_args.args[0])

	def test_tracking_number_ignored_on_deny(self):
		self.client.post(
			reverse("update_order_status", args=[self.order.id]),
			{"action": "denied", "tracking_number": "1Z999"},
		)
		self.order.refresh_from_db()
		self.assertEqual(self.order.tracking_number, "")

	def test_deny_order(self):
		self._update("denied")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.DENIED)
		self.assertEqual(self._buyer_layers(), 0)

	def test_only_fulfillment_stamps_fulfilled_at(self):
		# Denying (or reverting to pending) must not set a bogus fulfilled_at.
		self._update("denied")
		self.order.refresh_from_db()
		self.assertIsNone(self.order.fulfilled_at)

		fulfilled = Order.objects.create(owner=self.buyer, item=self.item)
		self._update("fulfilled", order=fulfilled)
		fulfilled.refresh_from_db()
		self.assertIsNotNone(fulfilled.fulfilled_at)

	def test_refund_restores_layers(self):
		self._update("refunded")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.REFUNDED)
		self.assertTrue(self.order.refunded)
		self.assertEqual(self._buyer_layers(), 50)

	def test_refunding_a_reviewer_item_returns_no_pearls(self):
		item = Item.objects.create(
			name="Grant", description="x", cost=0,
			kind=Item.Kind.REVIEWER, lapse_hours_cost=3,
		)
		order = Order.objects.create(owner=self.buyer, item=item, cost=3, review_currency=Item.ReviewCurrency.LAPSE_HOURS)
		self._update("refunded", order=order)
		order.refresh_from_db()
		self.assertTrue(order.refunded)
		self.assertEqual(self._buyer_layers(), 0)
		self.assertIn("3 lapse hours", self.slack_dm_mocks["shop"].call_args.args[0])

	def test_reviewer_items_cannot_be_edited_from_the_shop_page(self):
		item = Item.objects.create(
			name="Grant", description="x", cost=0,
			kind=Item.Kind.REVIEWER, t2_reviews_cost=3,
		)
		self.client.post(reverse("edit_item", args=[item.id]), {
			"name": "Hacked", "description": "x", "cost": "1", "kind": "regular",
		})
		item.refresh_from_db()
		self.assertEqual(item.name, "Grant")
		self.assertEqual(item.kind, Item.Kind.REVIEWER)

	def test_refunded_order_cannot_be_edited_again(self):
		self._update("refunded")
		response = self._update("fulfilled")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.REFUNDED)
		self.assertEqual(self._buyer_layers(), 50)
		self.assertIn(
			"This order has already been refunded and cannot be further edited.",
			message_texts(response),
		)

	def test_same_status_rejected(self):
		response = self._update("pending")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.PENDING)
		self.assertTrue(any("already" in m for m in message_texts(response)))

	def test_invalid_action_rejected(self):
		response = self._update("exploded")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.PENDING)
		self.assertIn("Invalid order action.", message_texts(response))

	def test_denied_order_can_be_marked_pending_again(self):
		self._update("denied")
		self._update("pending")
		self.order.refresh_from_db()
		self.assertEqual(self.order.status, Order.OrderStatus.PENDING)

	def test_deny_restores_stock(self):
		self.item.stock = 3
		self.item.save(update_fields=["stock"])
		self._update("denied")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 5)

	def test_refund_restores_stock(self):
		self.item.stock = 3
		self.item.save(update_fields=["stock"])
		self._update("refunded")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 5)

	def test_reverting_denied_to_pending_recommits_stock(self):
		self.item.stock = 3
		self.item.save(update_fields=["stock"])
		self._update("denied")
		self._update("pending")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 3)

	def test_fulfilling_pending_order_leaves_stock_unchanged(self):
		self.item.stock = 3
		self.item.save(update_fields=["stock"])
		self._update("fulfilled")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, 3)

	def test_unlimited_stock_untouched_on_deny(self):
		self.assertTrue(self.item.unlimited_stock)
		self._update("denied")
		self.item.refresh_from_db()
		self.assertEqual(self.item.stock, -1)


class ViewOrderAddressTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("fulfiller"), "fulfillment")
		self.client.force_login(self.admin)
		self.buyer = make_user("buyer", slack_id="U0BUYER")
		self.item = Item.objects.create(name="Thing", description="x", cost=25)
		self.order = Order.objects.create(
			owner=self.buyer, item=self.item, quantity=1, address_id="adr_1"
		)

	def _view(self, order=None):
		return self.client.post(
			reverse("view_order_address", args=[(order or self.order).id])
		)

	def test_fulfillment_perm_required(self):
		self.client.force_login(make_user("pleb"))
		self.assertEqual(self._view().status_code, 302)

	def test_get_not_allowed(self):
		self.assertEqual(
			self.client.get(reverse("view_order_address", args=[self.order.id])).status_code, 405
		)

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_returns_buyers_address_fetched_on_demand(self, mock_fetch):
		response = self._view()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["address"]["lines"], [
			"Test Person", "15 Falls Rd", "Shelburne, VT 05482", "US",
		])
		# Fetched with the buyer's credentials, not the fulfiller's.
		self.assertEqual(mock_fetch.call_args.args[0].user, self.buyer)

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_returns_buyers_name_email_and_phone(self, mock_fetch):
		self.assertEqual(self._view().json()["contact"], {
			"name": "Test Person",
			"email": "test.person@example.com",
			"phone": "+15555550123",
		})

	@patch.object(admin_shop, "fetch_userinfo", return_value={"addresses": [ADDRESS]})
	def test_missing_contact_claims_come_back_empty(self, mock_fetch):
		# A token issued without the name/email/phone scopes still has to show
		# the address rather than 500 on a claim that isn't there.
		response = self._view()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			response.json()["contact"], {"name": "", "email": "", "phone": ""}
		)

	@patch.object(
		admin_shop,
		"fetch_userinfo",
		return_value={"addresses": [dict(ADDRESS, phone_number="+15555550100")]},
	)
	def test_phone_falls_back_to_the_ordered_address(self, mock_fetch):
		self.assertEqual(self._view().json()["contact"]["phone"], "+15555550100")

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_address_and_contact_take_one_hca_call(self, mock_fetch):
		self._view()
		self.assertEqual(mock_fetch.call_count, 1)

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_viewing_an_address_is_audit_logged(self, mock_fetch):
		self._view()
		log = AuditLog.objects.get(action="view_order_address")
		self.assertEqual(log.actor, self.admin)
		self.assertEqual(log.metadata["order_id"], self.order.id)
		self.assertEqual(log.metadata["address_id"], "adr_1")

	@patch.object(admin_shop, "fetch_userinfo", return_value={"name": "Test Person"})
	def test_buyer_without_an_address(self, mock_fetch):
		response = self._view()
		self.assertEqual(response.status_code, 404)
		self.assertEqual(response.json()["error"], "no_address")

	@patch.object(admin_shop, "fetch_userinfo", side_effect=IdentityUnavailable("token expired"))
	def test_unavailable_identity_is_not_audit_logged(self, mock_fetch):
		response = self._view()
		self.assertEqual(response.status_code, 503)
		self.assertEqual(response.json()["error"], "address_unavailable")
		self.assertFalse(AuditLog.objects.filter(action="view_order_address").exists())

	def test_unknown_order_404(self):
		self.assertEqual(
			self.client.post(reverse("view_order_address", args=[9999])).status_code, 404
		)


class ViewUserAddressTests(BaseTestCase):
	"""The users page's lookup: same HCA fetch, its own audit trail."""

	def setUp(self):
		super().setUp()
		self.admin = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.admin)
		self.person = make_user("person", slack_id="U0PERSON")


	def _view(self, user=None):
		return self.client.post(reverse("view_user_address", args=[(user or self.person).id]))

	def test_organizer_perm_required(self):
		# Fulfillment can see a buyer's address on an order, not anyone's.
		self.client.force_login(grant_perms(make_user("fulfiller"), "fulfillment"))
		self.assertEqual(self._view().status_code, 302)

	def test_get_not_allowed(self):
		self.assertEqual(
			self.client.get(reverse("view_user_address", args=[self.person.id])).status_code, 405
		)

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_returns_the_users_primary_address_and_contact(self, mock_fetch):
		body = self._view().json()
		self.assertEqual(body["address"]["lines"], [
			"Test Person", "15 Falls Rd", "Shelburne, VT 05482", "US",
		])
		self.assertEqual(body["contact"]["email"], "test.person@example.com")
		self.assertEqual(mock_fetch.call_args.args[0].user, self.person)

	@patch.object(admin_shop, "fetch_userinfo", return_value=USERINFO)
	def test_viewing_an_address_is_audit_logged(self, mock_fetch):
		self._view()
		log = AuditLog.objects.get(action="view_user_address")
		self.assertEqual(log.actor, self.admin)
		self.assertEqual(log.target, f"User #{self.person.id}")
		self.assertEqual(log.metadata["user_id"], self.person.id)
		self.assertEqual(log.metadata["address_id"], "adr_1")

	@patch.object(admin_shop, "fetch_userinfo", return_value={"name": "Test Person"})
	def test_user_without_an_address_is_not_audit_logged(self, mock_fetch):
		response = self._view()
		self.assertEqual(response.status_code, 404)
		self.assertEqual(response.json()["error"], "no_address")
		self.assertFalse(AuditLog.objects.filter(action="view_user_address").exists())

	@patch.object(admin_shop, "fetch_userinfo", side_effect=IdentityUnavailable("token expired"))
	def test_unavailable_identity_is_not_audit_logged(self, mock_fetch):
		self.assertEqual(self._view().status_code, 503)
		self.assertFalse(AuditLog.objects.filter(action="view_user_address").exists())

	def test_unknown_user_404(self):
		self.assertEqual(
			self.client.post(reverse("view_user_address", args=[999999])).status_code, 404
		)

	def test_users_page_asks_before_fetching(self):
		with patch.dict(os.environ, {"DEFAULT_PFP": "https://example.com/pfp.png"}):
			response = self.client.get(reverse("users"))
		self.assertContains(response, reverse("view_user_address", args=[self.person.id]))
		self.assertContains(response, "data-address-confirm=")
		self.assertContains(response, 'id="address-popup"')
		# Rendering the page fetches nothing and logs nothing.
		self.assertFalse(AuditLog.objects.filter(action="view_user_address").exists())
