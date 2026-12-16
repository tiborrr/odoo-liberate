import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from odoo_liberate import cli


class SqlQuotingTest(unittest.TestCase):
    def test_sql_literal_escapes_quotes(self):
        self.assertEqual(cli.sql_literal("o'reilly"), "'o''reilly'")

    def test_sql_list_sorts_and_dedupes(self):
        self.assertEqual(cli.sql_list(["b", "a", "b"]), "'a', 'b'")

    def test_sql_identifier_escapes_quotes(self):
        self.assertEqual(cli.sql_identifier('my"db'), '"my""db"')


class VersionDetectionTest(unittest.TestCase):
    def test_major_version(self):
        self.assertEqual(cli.major_version("19.0.1.3"), "19.0")
        self.assertEqual(cli.major_version("saas~18.4.1.3"), "saas~18.4")
        self.assertIsNone(cli.major_version(None))
        self.assertIsNone(cli.major_version("garbage"))

    def test_bundled_lists_are_complete_and_exclude_enterprise(self):
        for version in ("17.0", "18.0", "19.0"):
            mods = cli.load_community_modules(version)
            self.assertGreater(len(mods), 600, version)
            for name in ("base", "web", "account", "mail"):
                self.assertIn(name, mods)
            for name in ("account_accountant", "web_enterprise", "account_reports"):
                self.assertNotIn(name, mods)
        # Odoo Online LGPL-3 modules that are not in Community
        for name in ("account_online_payment", "ai_fields", "hw_drivers"):
            self.assertNotIn(name, cli.load_community_modules("19.0"))

    def test_bundled_versions(self):
        self.assertEqual(cli.bundled_versions(), ["17.0", "18.0", "19.0"])

    def test_unknown_version_has_no_list(self):
        self.assertIsNone(cli.load_community_modules("saas~18.4"))
        self.assertIsNone(cli.load_community_modules(None))


class UninstallQueryTest(unittest.TestCase):
    def test_cascades_over_dependencies(self):
        q = cli.build_uninstall_query()
        self.assertIn("WITH RECURSIVE doomed", q)
        self.assertIn("license = 'OEEL-1'", q)
        self.assertIn("JOIN ir_module_module_dependency d ON d.module_id = m.id", q)
        self.assertIn("RETURNING name", q)
        self.assertNotIn("author IN", q)

    def test_community_list_only_targets_odoo_authored_modules(self):
        q = cli.build_uninstall_query(community_modules={"base", "account"})
        self.assertIn("author IN ('Odoo', 'Odoo S.A.', 'Odoo SA') AND name NOT IN ('account', 'base')", q)

    def test_addons_path_targets_any_missing_module(self):
        q = cli.build_uninstall_query(available_modules={"base", "custom"})
        self.assertIn("AND name NOT IN ('base', 'custom'))", q)
        self.assertNotIn("author IN", q)

    def test_scrub_queries_start_with_uninstall_and_reset_security_is_optional(self):
        plain = cli.build_scrub_queries()
        self.assertTrue(plain[0].startswith("WITH RECURSIVE doomed"))
        secure = cli.build_scrub_queries(reset_security=True)
        self.assertEqual(len(secure) - len(plain), len(cli.SECURITY_CLEANUP_QUERIES))

    def test_scrub_deactivates_crons_of_uninstalled_modules(self):
        crons = [q for q in cli.build_scrub_queries() if q.startswith("UPDATE ir_cron")]
        self.assertEqual(len(crons), 1)
        self.assertIn("model = 'ir.cron'", crons[0])
        self.assertIn("state = 'uninstalled'", crons[0])

    def test_pending_select_covers_all_pending_states(self):
        q = cli.build_pending_select()
        for state in ("to install", "to upgrade", "to remove"):
            self.assertIn(f"'{state}'", q)


class RestoreErrorsTest(unittest.TestCase):
    def test_classifies_expected_odoo_online_noise(self):
        lines = [
            "psql:/tmp/dump.sql:5: error: invalid command \\restrict",
            'psql:/tmp/dump.sql:53: ERROR:  extension "vector" is not available',
            "DETAIL:  Could not open extension control file",
            'psql:/tmp/dump.sql:60: ERROR:  role "odoo" does not exist',
            'psql:/tmp/dump.sql:70: ERROR:  relation "public.ai_embedding" does not exist',
            'psql:/tmp/dump.sql:80: ERROR:  type "public.vector" does not exist',
            'psql:/tmp/dump.sql:90: ERROR:  duplicate key value violates unique constraint "x"',
        ]
        stderr = "\n".join(lines)
        expected, unexpected = cli.classify_restore_errors(stderr)
        self.assertEqual(len(expected), 5)
        self.assertEqual(unexpected, ['ERROR:  duplicate key value violates unique constraint "x"'])


class AddonsPathTest(unittest.TestCase):
    def test_none_when_not_given(self):
        self.assertIsNone(cli.read_addons_path(None))

    def test_reads_addons_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            for d, name in (("a", "base"), ("b", "custom")):
                os.makedirs(os.path.join(tmp, d, name))
                open(os.path.join(tmp, d, name, "__manifest__.py"), "w").close()
            os.makedirs(os.path.join(tmp, "a", "not_a_module"))
            mods = cli.read_addons_path(f"{tmp}/a,{tmp}/b")
        self.assertEqual(mods, {"base", "custom"})

    def test_requires_base(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            cli.read_addons_path(tmp)


if __name__ == "__main__":
    unittest.main()
