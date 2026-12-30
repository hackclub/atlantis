from datetime import timedelta

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import AuditLog, Ship, ShipQueueDeferral
from ..views.admin.queue import QUEUES, next_item_id
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user


@override_settings(QUEUE_DEFERRALS_ENABLED=True)
class QueueDeferralTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.organizer = grant_perms(make_user("organizer"), "organizer")
        self.reviewer = grant_perms(make_user("reviewer"), "t1_review")
        self.client.force_login(self.organizer)
        project = make_project(make_user("author"), shippable=True)
        self.ships = [make_ship(project, journal_minutes=()) for _ in range(13)]
        self.target = self.ships[0]
        self.ids = [ship.pk for ship in self.ships]
        self.url = reverse("review_queue_deferral", args=["t1", self.target.pk])

    def order(self, user=None):
        return list(QUEUES["t1"].pending(user).values_list("pk", flat=True))

    def defer(self):
        return self.client.post(self.url, {"action": "defer", "reason": "Waiting on a staff handoff."})

    def test_global_order_next_and_undo(self):
        old_status, old_date = self.target.status, self.target.created_at
        self.assertEqual(self.order(), self.ids)
        self.assertEqual(self.defer().status_code, 302)
        self.assertEqual(self.order(), self.ids[1:11] + self.ids[:1] + self.ids[11:])
        self.assertEqual(self.order(self.reviewer), self.order())
        self.assertEqual(next_item_id("t1", user=self.reviewer), self.ids[1])
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.created_at), (old_status, old_date))
        entry = ShipQueueDeferral.objects.get(ship=self.target)
        self.assertEqual(entry.created_by, self.organizer)
        self.assertEqual(entry.follower_ids, self.ids[1:11])
        self.assertEqual(AuditLog.objects.filter(action="queue_deferral_created").count(), 1)
        self.defer()
        self.assertEqual(ShipQueueDeferral.objects.count(), 1)
        self.assertEqual(self.client.post(self.url, {"action": "undo"}).status_code, 302)
        self.assertEqual(self.order(), self.ids)
        self.assertEqual(AuditLog.objects.filter(action="queue_deferral_undone").count(), 1)
        self.defer()
        self.assertEqual(self.order(), self.ids)

    def test_expiry_and_completed_followers(self):
        self.defer()
        Ship.objects.filter(pk__in=self.ids[1:11]).update(status=Ship.ShipStatus.T2_QUEUE)
        self.assertEqual(self.order(), [self.ids[0], *self.ids[11:]])
        Ship.objects.filter(pk__in=self.ids[1:11]).update(status=Ship.ShipStatus.T1_QUEUE)
        ShipQueueDeferral.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.order(), self.ids)

    def test_requires_permission_post_and_reason(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.url, {"action": "defer", "reason": "  "}).status_code, 400)
        self.client.force_login(self.reviewer)
        self.assertEqual(self.defer().status_code, 403)
        self.assertFalse(ShipQueueDeferral.objects.exists())

    @override_settings(QUEUE_DEFERRALS_ENABLED=False)
    def test_disabled_by_default(self):
        self.assertEqual(self.defer().status_code, 404)
        self.assertEqual(self.order(), self.ids)
        self.assertFalse(ShipQueueDeferral.objects.exists())

    def test_t2_deferral_is_scoped_to_that_desk(self):
        Ship.objects.filter(pk__in=self.ids).update(status=Ship.ShipStatus.T2_QUEUE)
        url = reverse("review_queue_deferral", args=["t2", self.target.pk])
        self.assertEqual(self.client.post(url, {"action": "defer", "reason": "Staff handoff"}).status_code, 302)
        order = list(QUEUES["t2"].pending().values_list("pk", flat=True))
        self.assertEqual(order, self.ids[1:11] + self.ids[:1] + self.ids[11:])
        Ship.objects.filter(pk__in=self.ids).update(status=Ship.ShipStatus.T1_QUEUE)
        self.assertEqual(self.order(), self.ids)

    def test_review_page_shows_only_organizer_control(self):
        page = reverse("review_project", args=[self.target.pk])
        self.assertContains(self.client.get(page), "Defer up to 10 places")
        self.client.force_login(self.reviewer)
        self.assertNotContains(self.client.get(page), "Defer up to 10 places")
