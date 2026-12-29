from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import AuditLog, InternalComment, Ship, StepSweep
from ..views.helpers import PrintablesModelMissing, printables_has_step
from .base import (
	VALID_PRINTABLES_URL, BaseTestCase, grant_perms, make_journal, make_project, make_ship,
	make_user, message_texts, ship_checklist,
)


def model(*names, kind="otherFiles"):
	files = [{"id": str(i), "name": name, "folder": ""} for i, name in enumerate(names, 1)]
	return {"id": "1", "slug": "thing", "makesCount": 0, "stls": [], "gcodes": [], "slas": [],
		"otherFiles": [], kind: files}


def printables_url(model_id):
	return f"https://www.printables.com/model/{model_id}-thing"


class PrintablesHasStepTests(BaseTestCase):
	def test_step_and_stp_count_in_any_list_and_folder(self):
		self.assertTrue(printables_has_step(model("part.STP")))
		self.assertTrue(printables_has_step({**model("a.stl", kind="stls"), "otherFiles": [
			{"id": "9", "name": "Body.Step", "folder": "CAD/exports"},
		]}))

	def test_other_files_do_not(self):
		self.assertFalse(printables_has_step(model("part.stl", "notes.txt", "step", "part.step.zip")))
		self.assertFalse(printables_has_step(model()))


@override_settings(STEP_SWEEP_DELAY_SECONDS=0)
class StepSweepTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer", slack_id="UORG"), "organizer")
		self.client.force_login(self.organizer)
		self.answers = {}

		def lookup(model_id, fresh=False):
			answer = self.answers[model_id]
			if isinstance(answer, Exception):
				raise answer
			return answer

		patcher = patch("atlantis_site.views.helpers.get_model_info", side_effect=lookup)
		self.lookup = patcher.start()
		self.addCleanup(patcher.stop)
		patcher = patch("atlantis_site.views.helpers.send_slack_dm", return_value="1.0")
		self.dm = patcher.start()
		self.addCleanup(patcher.stop)

	def _ship(self, model_id, answer, status=Ship.ShipStatus.T1_QUEUE, slack_id="UOWNER", lapses_cleared=True, **project_kwargs):
		owner = make_user(f"owner{model_id}", slack_id=slack_id)
		project = make_project(owner, shippable=True, printablesUrl=printables_url(model_id), **project_kwargs)
		self.answers[model_id] = answer
		return make_ship(project, status=status, journal_minutes=(60,), timelapse_approved=lapses_cleared)

	def _start(self):
		return self.client.post(reverse("start_step_sweep"))

	def _status(self, ship):
		ship.refresh_from_db()
		return ship.status

	def test_requests_changes_only_on_t1_and_t2_ships_without_a_step_file(self):
		t1_bare = self._ship("101", model("a.stl"))
		t2_bare = self._ship("102", model("a.stl"), status=Ship.ShipStatus.T2_QUEUE, slack_id="UT2")
		t1_step = self._ship("103", model("a.stl", "a.step"))
		t2_gone = self._ship("104", PrintablesModelMissing("gone"), status=Ship.ShipStatus.T2_QUEUE)
		exempt = self._ship("105", model("a.stl"), step_exempt=True)
		t3 = self._ship("106", model("a.stl"), status=Ship.ShipStatus.T3_QUEUE)
		final = self._ship("107", model("a.stl"), status=Ship.ShipStatus.FINALIZED)
		held = self._ship("108", model("a.stl"), lapses_cleared=False)

		self._start()

		changes = Ship.ShipStatus.CHANGES_REQUESTED
		self.assertEqual(self._status(t1_bare), changes)
		self.assertEqual(self._status(t2_bare), changes)
		self.assertEqual(self._status(t2_gone), changes)
		self.assertEqual(self._status(t1_step), Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(self._status(exempt), Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(self._status(t3), Ship.ShipStatus.T3_QUEUE)
		self.assertEqual(self._status(final), Ship.ShipStatus.FINALIZED)
		self.assertEqual(self._status(held), Ship.ShipStatus.T1_QUEUE)
		# Nothing outside the two queues is even looked up.
		looked_up = {call.args[0] for call in self.lookup.call_args_list}
		self.assertFalse(looked_up & {"106", "107"})

		sweep = StepSweep.objects.get()
		self.assertIsNotNone(sweep.finished_at)
		# The queue as it stood: T1 and T2 ships only, held one included.
		self.assertEqual(len(sweep.ship_ids), 6)
		self.assertEqual((sweep.processed, sweep.changes_requested, sweep.kept, sweep.skipped, sweep.failed), (6, 3, 1, 2, 0))

		# Each owner is DM'd, and nothing goes to the checkpoint channel.
		self.assertEqual(sorted(call.args[1] for call in self.dm.call_args_list), ["UOWNER", "UOWNER", "UT2"])
		dm = self.dm.call_args_list[0].args[0]
		self.assertIn("Changes have been requested", dm)
		self.assertIn("resubmit", dm)
		for mock in self.slack_message_mocks.values():
			mock.assert_not_called()
		self.assertEqual(AuditLog.objects.filter(action="step_sweep_changes").count(), 3)
		self.assertTrue(InternalComment.objects.filter(ship=t1_bare, author=self.organizer).exists())

	def test_dms_wait_out_rate_limits_and_a_dm_that_never_goes_is_recorded(self):
		sent = self._ship("601", model("a.stl"), slack_id="USENT")
		dropped = self._ship("602", model("a.stl"), slack_id="UDROP")
		self.dm.side_effect = lambda text, slack_id, **kwargs: "" if slack_id == "UDROP" else "1.0"
		self._start()
		self.assertTrue(all(call.kwargs.get("rate_limit_retries") for call in self.dm.call_args_list))
		failures = AuditLog.objects.filter(action="step_sweep_dm_failed")
		self.assertEqual([log.metadata["project_id"] for log in failures], [dropped.project_id])
		# The ship is still sent back; only the DM needs following up.
		self.assertEqual(self._status(sent), Ship.ShipStatus.CHANGES_REQUESTED)
		self.assertEqual(self._status(dropped), Ship.ShipStatus.CHANGES_REQUESTED)

	def test_a_failed_lookup_changes_nothing(self):
		ship = self._ship("201", ValueError("timeout"))
		self._start()
		self.assertEqual(self._status(ship), Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(StepSweep.objects.get().failed, 1)
		self.dm.assert_not_called()

	def test_status_reports_progress_and_restarts_a_stalled_sweep(self):
		ship = self._ship("301", model("a.stl"))
		other = self._ship("302", model("a.stl"))
		# A sweep whose worker died after the first ship.
		sweep = StepSweep.objects.create(
			started_by=self.organizer, ship_ids=[ship.id, other.id], processed=1,
			runner="gone", heartbeat_at=timezone.now() - timedelta(minutes=10),
		)
		state = self.client.get(reverse("step_sweep_status")).json()
		self.assertFalse(state["running"])
		self.assertEqual((state["total"], state["processed"], state["changes_requested"]), (2, 2, 1))
		self.assertEqual((state["kept"], state["skipped"]), (0, 0))
		# Picked up where it stopped: the first ship isn't looked at again.
		self.assertEqual(self._status(ship), Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(self._status(other), Ship.ShipStatus.CHANGES_REQUESTED)
		sweep.refresh_from_db()
		self.assertIsNotNone(sweep.finished_at)

	def test_a_live_sweep_is_not_restarted_or_doubled(self):
		ship = self._ship("401", model("a.stl"))
		StepSweep.objects.create(
			started_by=self.organizer, ship_ids=[ship.id], runner="alive", heartbeat_at=timezone.now(),
		)
		page = self.client.get(reverse("manage_projects"))
		self.assertContains(page, 'data-running="1"')
		response = self._start()
		self.assertIn("A STEP check is already running.", message_texts(response))
		self.assertEqual(StepSweep.objects.count(), 1)
		self.assertEqual(self._status(ship), Ship.ShipStatus.T1_QUEUE)

	def test_cancel_stops_it(self):
		ship = self._ship("501", model("a.stl"))
		StepSweep.objects.create(
			started_by=self.organizer, ship_ids=[ship.id], runner="alive", heartbeat_at=timezone.now(),
		)
		self.client.post(reverse("cancel_step_sweep"))
		self.assertTrue(StepSweep.objects.get().cancelled)
		self.assertFalse(self.client.get(reverse("step_sweep_status")).json()["running"])

	def test_organizers_only(self):
		self.client.force_login(grant_perms(make_user("t2rev"), "t2_review"))
		self._start()
		self.assertFalse(StepSweep.objects.exists())
		self.assertNotEqual(self.client.get(reverse("step_sweep_status")).status_code, 200)

	def test_edit_modal_sets_the_exemption(self):
		project = make_project(make_user("owner"), title="Thing")
		data = {"editTitle": "Thing", "editDescription": "d", "editPrintablesUrl": VALID_PRINTABLES_URL,
			"editEditorModelUrl": "", "editStepExempt": "1"}
		self.client.post(reverse("admin_edit_project", args=[project.id]), data)
		project.refresh_from_db()
		self.assertTrue(project.step_exempt)
		del data["editStepExempt"]
		self.client.post(reverse("admin_edit_project", args=[project.id]), data)
		project.refresh_from_db()
		self.assertFalse(project.step_exempt)


class SentBackShipResubmitTests(BaseTestCase):
	@override_settings(STEP_SWEEP_DELAY_SECONDS=0)
	def test_owner_resubmits_into_t1_once_a_step_file_is_added(self):
		owner = make_user("owner")
		project = make_project(owner, shippable=True)
		ship = make_ship(project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		lookup = self.model_info_mocks[self.MODEL_INFO_TARGETS.index(
			"atlantis_site.views.client.projects.get_model_info")]
		with patch("atlantis_site.views.helpers.get_model_info", return_value=model("a.stl")):
			self.client.force_login(grant_perms(make_user("organizer"), "organizer"))
			self.client.post(reverse("start_step_sweep"))
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.CHANGES_REQUESTED)

		self.client.force_login(owner)
		lookup.return_value = model("a.stl")
		self.client.post(reverse("ship_project", args=[project.id]), ship_checklist())
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.CHANGES_REQUESTED)

		lookup.return_value = model("a.stl", "a.step")
		# Shipping is rate limited; this is a second try, not a burst.
		cache.clear()
		self.client.post(reverse("ship_project", args=[project.id]), ship_checklist())
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(Ship.objects.count(), 1)


class ShipNeedsStepFileTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("shipper")
		self.project = make_project(self.user, shippable=True)
		make_journal(self.project, time_spent=200)
		self.client.force_login(self.user)
		self.lookup = self.model_info_mocks[self.MODEL_INFO_TARGETS.index(
			"atlantis_site.views.client.projects.get_model_info")]

	def _ship(self):
		return self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())

	def test_no_step_file_blocks_shipping(self):
		self.lookup.return_value = model("a.stl")
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn("Your Printables page needs a STEP file (.step or .stp) before you can ship.", message_texts(response))
		page = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertFalse(page.context["can_ship"])

	def test_shipping_asks_printables_afresh(self):
		self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertTrue(self.lookup.call_args.kwargs.get("fresh"))

	def test_unreachable_printables_blocks_shipping(self):
		self.lookup.side_effect = ValueError("down")
		self._ship()
		self.assertEqual(Ship.objects.count(), 0)

	def test_exempt_project_ships_without_one(self):
		self.lookup.return_value = model("a.stl")
		self.project.step_exempt = True
		self.project.save()
		self._ship()
		self.assertEqual(Ship.objects.count(), 1)
