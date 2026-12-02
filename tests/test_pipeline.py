import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from skypoints.pipeline import run


HEADER = "|H|Member_Name|Member_Id|Enrollment_Date|Last_Flight_Date|Tier_Code|Agent_Name|State|Country|DOB|Is_Active\n"


class PipelineTest(unittest.TestCase):
    def setUp(self):
        """Give each pipeline test its own temporary files and database."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.database = self.folder / "test.db"

    def write(self, name, text):
        """Put sample input on disk so the test uses the normal file-reading path."""
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def global_feed(self, name, *rows):
        """Add the standard header so tests can focus on the profile rows that matter."""
        return self.write(name, HEADER + "\n".join(rows) + "\n")

    def query(self, sql):
        """Check saved database rows directly after the pipeline finishes."""
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(sql).fetchall()

    def load(self, profiles=(), redemptions=(), feed_date="2024-01-15", as_of="2024-01-16"):
        """Run a delivery using fixed dates unless a test needs a different one."""
        return run(self.database, feed_date, as_of, profiles, redemptions)

    def test_country_csv_contracts_and_id_namespaces(self):
        """Check all three country formats, including invalid dates and reused member IDs."""
        usa = self.write("usa.csv", "ID,Name,TierCode,EnrollmentDate,FlightDate\n001,Alex,GLD,1052022,1152022\n")
        ind = self.write("ind.csv", "ID,Name,DOB,TierCode,EnrollmentDate,Individual or Corporate,Flight Date\n"
                                    "001,Casey,1/4/2000,GLD,1/5/2022,C,1/15/2022\n")
        aus = self.write("aus.csv", "Unique ID,Member Name,Tier Type,Date of Birth,Date of Enrollment,Date of Flight\n"
                                    "001,Jordan,GLD,,2021-12-13,2022-01-15\n"
                                    "002,Taylor,GLD,,2021-13-13,2022-01-15\n")
        summary = self.load(profiles=[("usa", usa), ("ind", ind), ("aus", aus)])
        self.assertEqual(summary["members"], 3)
        self.assertEqual(summary["rejections"], 1)
        self.assertEqual(self.query("SELECT member_key, enrollment_date, age FROM table_usa"),
                         [("usa:001", "2022-01-05", None)])
        self.assertEqual(self.query("SELECT member_key, member_type, age FROM table_india"), [("ind:001", "C", 24)])
        self.assertEqual(self.query("SELECT member_key, enrollment_date, age FROM table_australia"),
                         [("aus:001", "2021-12-13", None)])
        self.assertEqual(self.query("SELECT reason FROM rejected_record"), [("enrollment_date has an invalid date",)])

    def test_alternate_global_header_carries_an_optional_post_code(self):
        """Check that postcodes can be blank, keep leading zeros, and reject letters."""
        header = HEADER.replace("|Country|DOB|", "|Country|Post_Code|DOB|")
        source = self.write("postal.psv", header
                            + "|D|Alex|42|20190101||GLD||MA|USA|02108|01161990|A\n"
                            + "|D|Casey|43|20190101||GLD||MA|USA||01161990|A\n"
                            + "|D|Taylor|44|20190101||GLD||MA|USA|12A45|01161990|A\n")
        self.assertEqual(self.load(profiles=[("global", source)])["rejections"], 1)
        self.assertEqual(self.query("SELECT post_code FROM table_usa ORDER BY member_key"), [("02108",), (None,)])

    def test_newer_profile_moves_country_and_older_delivery_cannot_move_it_back(self):
        """Check that an older delivery stays in history without undoing a country move."""
        new = self.global_feed("new.psv", "|D|Alex|42|20190101||GLD||VIC|AU|01161990|A")
        old = self.global_feed("old.psv", "|D|Alex|42|20190101|20231017|GLD||WA|USA|01161990|A")
        self.load(profiles=[("global", old)])
        self.assertEqual(self.query("SELECT age, stale_member FROM table_usa"), [(34, 1)])
        self.load(profiles=[("global", new)], feed_date="2024-01-16")
        self.assertEqual(self.query("SELECT member_key FROM table_usa"), [])
        self.assertEqual(self.query("SELECT member_key, age, stale_member FROM table_australia"), [("global:42", 34, None)])
        late = self.global_feed("late.psv", "|D|Alex|42|20190101||GLD||ON|CAN|01161990|A")
        self.load(profiles=[("global", late)], feed_date="2024-01-14")
        self.assertEqual(self.query("SELECT country FROM stage_member"), [("AUS",)])
        self.assertEqual(self.query("SELECT count(*) FROM profile_version"), [(3,)])

    def test_staleness_boundary_and_birthday_refresh_without_new_input(self):
        """Check that age and the 90-day flag update when only the reporting date changes."""
        source = self.global_feed("first.psv", "|D|Alex|42|20190101|20231017|GLD||NCR|PHIL|01161990|A")
        self.load(profiles=[("global", source)], as_of="2024-01-15")
        self.assertEqual(self.query("SELECT age, stale_member FROM table_philippines"), [(33, 0)])
        self.load()
        self.assertEqual(self.query("SELECT age, stale_member FROM table_philippines"), [(34, 1)])

    def test_country_publication_leaves_unchanged_members_alone(self):
        """Catch needless writes during a replay or a move by a different member."""
        first = self.global_feed("first.psv",
                                 "|D|Alex|42|20190101||GLD||WA|USA||A",
                                 "|D|Casey|43|20190101||GLD||WA|USA||A")
        self.load(profiles=[("global", first)])
        self.query("""
            CREATE TRIGGER keep_untouched_member BEFORE DELETE ON table_usa
            WHEN OLD.member_key = 'global:43'
            BEGIN
                SELECT RAISE(ABORT, 'unchanged member was rewritten');
            END
        """)
        self.load(profiles=[("global", first)])
        move = self.global_feed("move.psv", "|D|Alex|42|20190101||GLD||BC|CAN||A")
        self.load(profiles=[("global", move)], feed_date="2024-01-16")
        self.assertEqual(self.query("SELECT member_key FROM table_usa"), [("global:43",)])
        self.assertEqual(self.query("SELECT member_key FROM table_canada"), [("global:42",)])

    def test_duplicate_file_and_identical_versions_are_noops_but_conflict_is_rejected(self):
        """Check that repeats keep totals steady and same-date conflicts are reported."""
        row = "|D|Alex|42|20190101||GLD||WA|USA||A"
        first = self.global_feed("first.psv", row, row)
        self.assertEqual(self.load(profiles=[("global", first)]), self.load(profiles=[("global", first)]))
        conflict = self.global_feed("conflict.psv", "|D|Alex|42|20190101||GLD||WA|CAN||A")
        self.assertEqual(self.load(profiles=[("global", conflict)])["rejections"], 1)
        self.assertEqual(self.query("SELECT country FROM stage_member"), [("USA",)])
        self.assertEqual(self.query("SELECT count(*) FROM profile_version"), [(1,)])

    def test_country_audit_finds_missing_duplicate_and_outdated_rows(self):
        """Create bad country records to show that the audit can find them."""
        source = self.global_feed("first.psv",
                                  "|D|Alex|42|20190101||GLD||WA|USA||A",
                                  "|D|Casey|43|20190101||GLD||WA|USA||A")
        self.load(profiles=[("global", source)])
        self.assertEqual(self.query("SELECT * FROM country_publication_issue"), [])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM table_usa WHERE member_key = 'global:43'")
            db.execute("INSERT INTO table_canada SELECT * FROM table_usa")
            db.execute("UPDATE table_usa SET stale_member = 0")
        self.assertCountEqual(self.query("SELECT * FROM country_publication_issue"), [
            ("global:43", "USA", "missing_from_target"),
            ("global:42", "CAN", "unexpected_in_target"),
            ("global:42", None, "published_more_than_once"),
            ("global:42", "USA", "outdated_snapshot"),
        ])

    def test_missing_mandatory_fields_and_unknown_country_are_rejected(self):
        """Check that invalid profiles are reported while a valid profile still loads."""
        source = self.global_feed("invalid.psv",
                                  "|D||41|20190101||GLD||WA|USA||A",
                                  "|D|Alex||20190101||GLD||WA|USA||A",
                                  "|D|Casey|43|||GLD||WA|USA||A",
                                  "|D|Taylor|44|20190101||GLD||WA|XXX||A",
                                  "|D|Jordan|45|20190101||GLD||WA|USA||A")
        summary = self.load(profiles=[("global", source)])
        self.assertEqual(summary["rejections"], 4)
        self.assertEqual(summary["members"], 1)

    def test_each_redemption_is_validated_and_unmatched_members_are_retained(self):
        """Check bad items, missing member matches, and a later transaction status update."""
        source = self.global_feed("members.psv", "|D|Alex|42|20190101||GLD||WA|USA||A")
        item = {"txn_id": "R1", "txn_date": "20240110", "partner": "Demo", "miles_redeemed": 100, "status": "PENDING"}
        envelope = {"member_id": "42", "feed_date": "20240115", "redemptions": [item, {**item, "miles_redeemed": True}]}
        orphan = {**envelope, "member_id": "99", "redemptions": [{**item, "txn_id": "R2"}]}
        feed = self.write("redemptions.jsonl", "\n".join((json.dumps(envelope), "{", json.dumps(orphan))))
        summary = self.load(profiles=[("global", source)], redemptions=[feed])
        self.assertEqual(summary["rejections"], 2)
        self.assertEqual(self.query("SELECT filename, feed_date, record_number, item_number "
                                    "FROM rejection_report ORDER BY record_number"),
                         [("redemptions.jsonl", "2024-01-15", 1, 2), ("redemptions.jsonl", "2024-01-15", 2, None)])
        self.assertEqual(self.query("SELECT txn_id, country FROM redemption_with_member ORDER BY txn_id"),
                         [("R1", "USA"), ("R2", None)])
        updated = {**envelope, "feed_date": "20240116", "redemptions": [{**item, "status": "COMPLETED"}]}
        next_feed = self.write("next.json", json.dumps(updated, indent=2))
        self.load(redemptions=[next_feed], feed_date="2024-01-16")
        self.assertEqual(self.query("SELECT status FROM redemption WHERE txn_id = 'R1'"), [("COMPLETED",)])

    def test_malformed_file_rolls_back_other_writes_in_same_run(self):
        """Check that a bad file undoes the current delivery and keeps earlier deliveries."""
        existing = self.global_feed("existing.psv", "|D|Alex|42|20190101||GLD||WA|USA||A")
        original = self.load(profiles=[("global", existing)])
        pending = self.global_feed("pending.psv", "|D|Casey|43|20190101||GLD||WA|USA||A")
        broken = self.write("broken.csv", 'ID,Name,TierCode,EnrollmentDate,FlightDate\n1,"open\n')
        with self.assertRaisesRegex(ValueError, "usa input broken.csv"):
            self.load(profiles=[("global", pending), ("usa", broken)])
        self.assertEqual(self.load(), original)
        self.assertEqual(self.load(profiles=[("global", pending)])["members"], 2)

    def test_ambiguous_json_is_rejected_in_both_input_formats(self):
        """Check that unclear JSON is rejected at line level or file level as appropriate."""
        duplicate = '{"member_id":"42","member_id":"99","feed_date":"20240115","redemptions":[]}'
        non_finite = '{"member_id":"42","feed_date":"20240115","redemptions":[{"miles_redeemed":NaN}]}'
        valid = ('{"member_id":"42","feed_date":"20240115","redemptions":[{"txn_id":"R1",'
                 '"txn_date":"20240110","partner":"Demo","miles_redeemed":100,"status":"PENDING"}]}')
        stream = self.write("feed.jsonl", "\n".join((duplicate, non_finite, valid)))
        summary = self.load(redemptions=[stream])
        self.assertEqual((summary["redemptions"], summary["rejections"]), (1, 2))
        self.assertEqual(self.query("SELECT record_number, reason FROM rejection_report ORDER BY record_number"), [
            (1, "JSON object contains duplicate keys"), (2, "non-finite JSON number"),
        ])
        document = self.write("feed.json", f"[{valid},{duplicate}]")
        with self.assertRaisesRegex(ValueError, "redemptions input feed.json: JSON object contains duplicate keys"):
            self.load(redemptions=[document])
        self.assertEqual(self.load(), summary)


if __name__ == "__main__":
    unittest.main()
