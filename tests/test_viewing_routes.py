"""Consecutive viewing routes: clock-ordered chains, walking time and safe amendments."""
from domain import audience, programming, routes, sensory_review
from domain.seed import AS_OF, AUDIENCE
from runtime.dispatch import invoke

from tests.support import CinemaCase


class RouteCase(CinemaCase):
    def build(self, label="ROUTE-1", **changes):
        body = {"route": label, "audience": AUDIENCE, "as_of": AS_OF, "max_stops": 3, **changes}
        return routes.create(self.db, body)

    def navigable(self, seconds=180):
        for here, there in (("HALL-A", "HALL-B"), ("HALL-B", "HALL-A")):
            routes.set_walk(self.db, {"from_venue": here, "to_venue": there, "seconds": seconds})

    def ticket(self, showing, ticket, checked, moment, **extra):
        return routes.admit(self.db, {"route": "ROUTE-1", "as_of": moment, "showing": showing,
                                      "ticket": ticket, "checked_at": checked, **extra})

    def amend(self, **body):
        return routes.amend(self.db, {"route": "ROUTE-1", "version": 1, **body})

    def floors(self, card):
        return [stop["showing"] for stop in card["stops"]]

    def published(self):
        staged = programming.stage(self.db, {
            "showing": "FOG-18", "previous_version": 1, "venue": "HALL-A",
            "permit": "RIGHT-FOG-FILM", "starts": 18100, "ends": 19000, "volume_cap": 55,
            "moving_light": False, "intermission": False, "arrangement": "gentle"})
        sensory_review.record(self.db, {"code": "FOG-V2", "showing": "FOG-18",
                                        "version": staged["version"], "observed": 17400,
                                        "maximum_db": 44, "aisle_lux": 19, "captions_verified": True,
                                        "flashing_seen": False, "setup_ref": "PROBE-FOG-V2"})
        programming.publish(self.db, {"showing": "FOG-18", "version": staged["version"], "as_of": AS_OF})
        return staged["version"]


class PlanTest(RouteCase):
    def test_sessions_are_ordered_by_clock_instead_of_recommendation_rank(self):
        self.navigable()
        card = self.build()
        self.assertEqual(self.floors(card), ["FOG-18", "PINE-19", "WATER-20"])
        starts = [stop["starts"] for stop in card["stops"]]
        self.assertEqual(starts, sorted(starts))

    def test_change_of_room_leaves_the_measured_walk(self):
        self.navigable()
        card = self.build()
        water = next(stop for stop in card["stops"] if stop["showing"] == "WATER-20")
        self.assertEqual(water["walk_before"], 180)
        pine = next(stop for stop in card["stops"] if stop["showing"] == "PINE-19")
        self.assertEqual(pine["walk_before"], 0)

    def test_short_changeover_drops_the_later_session(self):
        self.navigable(seconds=400)
        card = self.build()
        self.assertEqual(self.floors(card), ["FOG-18", "WATER-20"])
        self.assertNotIn("PINE-19", self.floors(card))

    def test_sessions_must_fit_one_availability_window(self):
        audience.update(self.db, self.profile(windows=[{"opens": 19000, "closes": 25000}]))
        card = self.build()
        self.assertEqual(self.floors(card), ["PINE-19", "WATER-20"])

    def test_observed_caption_loss_removes_a_candidate(self):
        sensory_review.record(self.db, {"code": "WATER-NO-CAPTIONS", "showing": "WATER-20", "version": 1,
                                        "observed": 17400, "maximum_db": 43, "aisle_lux": 22,
                                        "captions_verified": False, "flashing_seen": False,
                                        "setup_ref": "PROBE-WATER-NO"})
        card = self.build()
        self.assertNotIn("WATER-20", self.floors(card))

    def test_named_films_are_flagged_and_kept_when_feasible(self):
        card = self.build(films=["WATER-FILM"])
        self.assertEqual(card["requested_films"], ["WATER-FILM"])
        water = next(stop for stop in card["stops"] if stop["showing"] == "WATER-20")
        self.assertEqual(water["requested"], True)

    def test_undeclared_walks_use_the_conservative_default(self):
        self.db.execute("DELETE FROM cinema_walks")
        card = self.build()
        self.assertEqual([stop["walk_before"] for stop in card["stops"]],
                         [0, 0, routes.DEFAULT_WALK])

    def test_walk_times_report_declared_and_default_pairs(self):
        self.navigable()
        table = routes.walking_times(self.db, {})
        declared = [item for item in table["pairs"] if item["declared"]]
        self.assertEqual(len(declared), 6)
        self.assertTrue(all(item["seconds"] == 180 for item in declared
                            if {item["from_venue"], item["to_venue"]} == {"HALL-A", "HALL-B"}))


class AmendmentTest(RouteCase):
    def test_a_validated_stop_stays_and_the_rest_is_replanned_from_its_reported_exit(self):
        self.navigable(seconds=400)
        self.build(max_stops=2)
        amended = self.amend(as_of=20100, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100}])
        self.assertEqual(self.floors(amended), ["FOG-18"])
        self.assertTrue(amended["stops"][0]["validated"])
        self.assertEqual([(item["showing"], item["reason"]) for item in amended["replaced"]],
                         [("WATER-20", "walking_time_conflict")])

    def test_untouched_session_that_already_started_leaves_as_already_started(self):
        self.navigable()
        self.build()
        amended = self.amend(as_of=20100, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100}])
        self.assertEqual([(item["showing"], item["reason"]) for item in amended["replaced"]],
                         [("PINE-19", "already_started")])
        self.assertEqual(self.floors(amended), ["FOG-18", "WATER-20"])

    def test_two_tickets_from_the_same_day_are_both_honoured(self):
        self.navigable()
        self.build()
        amended = self.amend(as_of=19320, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 18930},
            {"showing": "PINE-19", "ticket": "T-PINE", "checked_at": 19310}])
        self.assertEqual([item["showing"] for item in amended["admissions"]], ["FOG-18", "PINE-19"])
        self.assertTrue(all(stop["validated"] for stop in amended["stops"]
                            if stop["showing"] in {"FOG-18", "PINE-19"}))

    def test_ticket_for_a_stop_the_reported_exit_makes_unreachable_is_refused(self):
        self.navigable()
        self.build()
        amended = self.amend(as_of=20100, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100},
            {"showing": "PINE-19", "ticket": "T-PINE", "checked_at": 19310}])
        self.assertEqual([(item["showing"], item["reason"]) for item in amended["refused"]],
                         [("PINE-19", "walking_time_conflict")])
        self.assertEqual([item["showing"] for item in amended["admissions"]], ["FOG-18"])

    def test_a_ticket_for_an_already_replaced_session_is_refused(self):
        self.navigable(seconds=400)
        self.build(max_stops=2)
        first = self.amend(as_of=20100, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100}])
        self.assertEqual([item["showing"] for item in first["replaced"]], ["WATER-20"])
        second = routes.amend(self.db, {"route": "ROUTE-1", "version": 2, "as_of": 20100,
                                        "admissions": [{"showing": "WATER-20", "ticket": "T-WATER",
                                                        "checked_at": 20410}]})
        self.assertEqual([(item["showing"], item["reason"]) for item in second["refused"]],
                         [("WATER-20", "replaced")])
        self.assertEqual(second["admissions"], [])

    def test_checked_ticket_carrying_a_late_exit_anchors_the_rest_of_the_route(self):
        self.navigable(seconds=400)
        self.build(max_stops=2)
        amended = self.amend(as_of=19420, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-B", "reported_at": 19400}])
        self.assertEqual(self.floors(amended), ["FOG-18", "WATER-20"])
        self.assertEqual(amended["stops"][1]["walk_before"], 400)

    def test_checked_ticket_whose_exit_is_back_in_hall_a_keeps_the_route_reachable(self):
        self.navigable(seconds=400)
        self.build(max_stops=2)
        amended = self.amend(as_of=19420, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 19400}])
        self.assertEqual(self.floors(amended)[0], "FOG-18")
        self.assertTrue(all(stop["starts"] >= 19400 for stop in amended["stops"][1:]))

    def test_amendment_reports_a_revision_changed_stop_as_replaced(self):
        self.navigable()
        self.build()
        self.db.execute("UPDATE event_showings SET active=NULL WHERE code='WATER-20'")
        amended = self.amend(as_of=19450)
        self.assertIn("WATER-20", [item["showing"] for item in amended["replaced"]])
        reason = next(item["reason"] for item in amended["replaced"] if item["showing"] == "WATER-20")
        self.assertEqual(reason, "revision_changed")

    def test_repeated_amendment_is_answered_identically(self):
        self.navigable(seconds=400)
        self.build(max_stops=2)
        body = {"as_of": 19420, "admissions": [
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100}]}
        first = self.amend(**body)
        second = self.amend(**body)
        self.assertEqual(second, first)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM route_admissions").fetchone()[0], 1)

    def test_ticket_retry_is_answered_without_duplicate_evidence(self):
        self.navigable()
        self.build()
        first = self.ticket("FOG-18", "T-FOG", 18010, 19400,
                            reported_venue="HALL-A", reported_at=20100)
        again = self.ticket("FOG-18", "T-FOG", 18010, 19400,
                            reported_venue="HALL-A", reported_at=20100)
        self.assertEqual(first["duplicate"], False)
        self.assertEqual(again["duplicate"], True)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM route_admissions").fetchone()[0], 1)

    def test_a_different_ticket_for_an_checked_stop_is_refused(self):
        self.navigable()
        self.build()
        self.ticket("FOG-18", "T-FOG", 18010, 19400,
                    reported_venue="HALL-A", reported_at=19400)
        amended = self.amend(as_of=19410, admissions=[
            {"showing": "FOG-18", "ticket": "T-DIFFERENT", "checked_at": 18010}])
        self.assertEqual([(item["showing"], item["reason"]) for item in amended["refused"]],
                         [("FOG-18", "ticket_already_used")])
        self.assertEqual(amended["admissions"], [])

    def test_new_revision_replaces_the_session_slot(self):
        self.navigable()
        card = self.build()
        self.assertIn("FOG-18", self.floors(card))
        version = self.published()
        amended = self.amend(as_of=17550)
        fog = next(stop for stop in amended["stops"] if stop["showing"] == "FOG-18")
        self.assertEqual(fog["version"], version)
        self.assertEqual(fog["starts"], 18100)
        self.assertFalse(fog["retained"])

    def test_amendment_replans_only_sessions_after_the_anchor(self):
        self.navigable()
        self.build()
        amended = self.amend(as_of=18930, films=["WATER-FILM"])
        self.assertTrue(all(stop["starts"] > 18930 for stop in amended["stops"]))
        self.assertEqual(amended["requested_films"], ["WATER-FILM"])

    def test_amendment_refuses_a_closed_route(self):
        self.navigable()
        self.build()
        routes.close(self.db, {"route": "ROUTE-1", "reason": "观众提前离场"})
        self.invalid("closed", routes.amend, {"route": "ROUTE-1", "as_of": AS_OF, "version": 1})

    def test_stale_route_version_is_refused(self):
        self.navigable()
        self.build()
        self.amend(as_of=AS_OF)
        self.invalid("version changed", routes.amend,
                     {"route": "ROUTE-1", "as_of": AS_OF + 10, "version": 1})

    def test_amendment_carries_walk_corrections_in_the_same_transaction(self):
        self.navigable()
        self.build(max_stops=2)
        self.amend(as_of=19420, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 19400}],
            walks=[{"from_venue": "HALL-A", "to_venue": "HALL-B", "seconds": 500}])
        self.assertEqual(routes.walk_time(self.db, "HALL-A", "HALL-B"), 500)


class ReadTest(RouteCase):
    def test_public_read_flags_every_replaced_session_with_its_reason(self):
        self.navigable()
        self.build()
        self.amend(as_of=20100, admissions=[
            {"showing": "FOG-18", "ticket": "T-FOG", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 20100}])
        seen = routes.visible(self.db, {"route": "ROUTE-1", "as_of": 20150})
        self.assertEqual([(item["showing"], item["reason"]) for item in seen["replaced"]],
                         [("PINE-19", "already_started")])
        self.assertEqual([stop["showing"] for stop in seen["stops"]], ["FOG-18", "WATER-20"])
        self.assertEqual(seen["stops"][0]["validated"], True)

    def test_public_read_suppresses_a_session_whose_revision_changed(self):
        self.navigable()
        self.build()
        self.published()
        seen = routes.visible(self.db, {"route": "ROUTE-1", "as_of": 17550})
        self.assertIn({"showing": "FOG-18", "version": 1, "reason": "revision_changed"},
                      seen["suppressed"])
        self.assertNotIn("FOG-18", [stop["showing"] for stop in seen["stops"]])

    def test_public_read_holds_the_route_once_every_session_has_started(self):
        self.navigable()
        self.build()
        seen = routes.visible(self.db, {"route": "ROUTE-1", "as_of": 20500})
        self.assertEqual(seen["status"], "hold")
        self.assertEqual({item["reason"] for item in seen["suppressed"]}, {"already_started"})

    def test_public_read_refuses_a_closed_route(self):
        self.navigable()
        self.build()
        routes.close(self.db, {"route": "ROUTE-1", "reason": "观众提前离场"})
        self.invalid("no longer open", routes.visible, {"route": "ROUTE-1", "as_of": AS_OF})

    def test_card_reports_each_stop_and_its_ticket_evidence(self):
        self.navigable()
        self.build()
        self.ticket("FOG-18", "T-FOG", 18010, 19400,
                    reported_venue="HALL-A", reported_at=19400)
        card = routes.describe(self.db, {"route": "ROUTE-1", "as_of": 19400})
        self.assertEqual(card["stops"][0]["showing"], "FOG-18")
        self.assertEqual(card["admissions"][0]["ticket"], "T-FOG")

    def test_board_lists_every_route_without_leaking_tickets(self):
        self.navigable()
        self.build()
        self.ticket("FOG-18", "T-FOG", 18010, 19400,
                    reported_venue="HALL-A", reported_at=19400)
        board = routes.board(self.db, {"as_of": AS_OF})
        row = next(item for item in board["routes"] if item["route"] == "ROUTE-1")
        self.assertEqual(row["stops"], 3)
        self.assertEqual(set(row), {"route", "audience", "version", "state", "max_stops", "stops", "replaced"})
        self.assertNotIn("T-FOG", str(board))

    def test_check_ticket_after_amendment_time_is_refused(self):
        self.navigable()
        self.build()
        self.invalid("after amendment", routes.admit,
                     {"route": "ROUTE-1", "as_of": 18000, "showing": "FOG-18",
                      "ticket": "T-FOG", "checked_at": 18100})

    def test_reported_exit_cannot_lie_before_the_check(self):
        self.navigable()
        self.build()
        self.invalid("precede", routes.admit,
                     {"route": "ROUTE-1", "as_of": 19400, "showing": "FOG-18",
                      "ticket": "T-FOG", "checked_at": 18900, "reported_at": 18800})


class CommandTest(RouteCase):
    def test_only_staff_desks_manipulate_routes(self):
        self.navigable()
        self.db.commit()
        invoke("create-route", {"route": "R-OPS", "audience": AUDIENCE, "as_of": AS_OF,
                                "max_stops": 2}, "operator", self.path)
        found = invoke("public-route", {"route": "R-OPS", "as_of": AS_OF}, "viewer", self.path)
        self.assertEqual([stop["showing"] for stop in found["stops"]][0], "FOG-18")
        with self.assertRaisesRegex(Exception, "Role"):
            invoke("amend-route", {"route": "R-OPS", "as_of": AS_OF, "version": 1}, "viewer", self.path)

    def test_walk_times_are_administrative(self):
        self.db.commit()
        with self.assertRaisesRegex(Exception, "Role"):
            invoke("set-walk-time", {"from_venue": "HALL-A", "to_venue": "HALL-B",
                                     "seconds": 240}, "operator", self.path)
        admin = invoke("set-walk-time", {"from_venue": "HALL-A", "to_venue": "HALL-B",
                                         "seconds": 240}, "admin", self.path)
        self.assertEqual(admin["seconds"], 240)
        listing = invoke("walking-times", {}, "viewer", self.path)
        self.assertTrue(any(item["from_venue"] == "HALL-A" and item["seconds"] == 240
                            for item in listing["pairs"] if item["declared"]))

    def test_retried_http_amendment_reuses_the_reply(self):
        self.navigable()
        self.db.commit()
        invoke("create-route", {"route": "R-KEY", "audience": AUDIENCE, "as_of": AS_OF,
                                "max_stops": 2}, "operator", self.path)
        body = {"route": "R-KEY", "as_of": 19000, "version": 1, "admissions": [
            {"showing": "FOG-18", "ticket": "T-ONE", "checked_at": 18010,
             "reported_venue": "HALL-A", "reported_at": 18930}]}
        first = invoke("amend-route", body, "operator", self.path, "route-amend-1")
        second = invoke("amend-route", body, "operator", self.path, "route-amend-1")
        self.assertEqual(second, first)
