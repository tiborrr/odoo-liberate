"""End-to-end test against a real PostgreSQL server.

Builds a small Odoo Online-like backup zip (a fake but representative Odoo schema), runs the
CLI exactly as a user would, and checks the resulting database. Skipped unless
ODOO_LIBERATE_PG_TESTS=1; connection settings come from PGHOST/PGPORT/PGUSER/PGPASSWORD and
the user must be a superuser that can create databases (like the official postgres image's).
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")

DUMP_SQL = r"""
\restrict abc123
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE TABLE ir_module_module (id serial PRIMARY KEY, name varchar, state varchar, license varchar,
                               author varchar, latest_version varchar);
CREATE TABLE ir_module_module_dependency (id serial PRIMARY KEY, name varchar, module_id integer);
CREATE TABLE ir_model_data (id serial PRIMARY KEY, module varchar, name varchar, model varchar, res_id integer);
CREATE TABLE ir_ui_view (id integer PRIMARY KEY, active boolean DEFAULT true);
CREATE TABLE ir_ui_menu (id integer PRIMARY KEY, active boolean DEFAULT true);
CREATE TABLE ir_cron (id integer PRIMARY KEY, active boolean DEFAULT true);
CREATE TABLE ir_act_window (id integer PRIMARY KEY, view_mode varchar);
CREATE TABLE ir_act_window_view (id serial PRIMARY KEY, view_mode varchar);
CREATE TABLE res_users (id serial PRIMARY KEY, login varchar, password varchar, totp_secret varchar);
CREATE TABLE account_move (id serial PRIMARY KEY, name varchar);
ALTER TABLE account_move OWNER TO odoo;

CREATE TABLE public.ai_embedding (id serial PRIMARY KEY, embedding_vector public.vector(1536));
ALTER TABLE public.ai_embedding OWNER TO odoo;

INSERT INTO ir_module_module (id, name, state, license, author, latest_version) VALUES
  (1, 'base',                           'installed', 'LGPL-3', 'Odoo S.A.', '19.0.1.3'),
  (2, 'account',                        'installed', 'LGPL-3', 'Odoo S.A.', '19.0.1.4'),
  (3, 'account_accountant',             'installed', 'OEEL-1', 'Odoo S.A.', '19.0.1.1'),
  (4, 'account_online_synchronization', 'installed', 'OEEL-1', 'Odoo S.A.', '19.0.1.0'),
  (5, 'account_online_payment',         'installed', 'LGPL-3', 'Odoo S.A.', '19.0.1.0'),
  (6, 'hw_drivers',                     'installed', 'LGPL-3', 'Odoo S.A.', '19.0.1.0'),
  (7, 'acme_custom',                    'installed', 'LGPL-3', 'Acme',      '19.0.1.0'),
  (8, 'acme_accountant_ext',            'installed', 'LGPL-3', 'Acme',      '19.0.1.0'),
  (9, 'web_gantt',                      'uninstalled', 'OEEL-1', 'Odoo S.A.', NULL);

INSERT INTO ir_module_module_dependency (name, module_id) VALUES
  ('base', 2), ('account', 3), ('account', 4),
  ('account_online_synchronization', 5),
  ('account', 7), ('account_accountant', 8);

INSERT INTO ir_ui_view (id) VALUES (1), (2);
INSERT INTO ir_ui_menu (id) VALUES (1), (2);
INSERT INTO ir_cron (id) VALUES (1), (2), (3);
INSERT INTO ir_model_data (module, name, model, res_id) VALUES
  ('account', 'view_move_form', 'ir.ui.view', 1),
  ('account_online_payment', 'view_payment', 'ir.ui.view', 2),
  ('account', 'menu_finance', 'ir.ui.menu', 1),
  ('account_accountant', 'menu_accounting', 'ir.ui.menu', 2),
  ('account', 'ir_cron_auto_post', 'ir.cron', 1),
  ('account_online_synchronization', 'online_sync_cron', 'ir.cron', 2),
  ('hw_drivers', 'iot_cron', 'ir.cron', 3);

INSERT INTO ir_act_window (id, view_mode) VALUES (1, 'list,form,gantt'), (2, 'grid,list');
INSERT INTO ir_act_window_view (view_mode) VALUES ('gantt'), ('list');
INSERT INTO res_users (login, password) VALUES ('admin', 'cloud-hash');
INSERT INTO account_move (name) VALUES ('INV/2026/0001'), ('Café');

CREATE INDEX account_move__name_index ON public.account_move
  USING gin (public.unaccent((name)::text) public.gin_trgm_ops);
\unrestrict abc123
"""


@unittest.skipUnless(os.environ.get("ODOO_LIBERATE_PG_TESTS") == "1", "set ODOO_LIBERATE_PG_TESTS=1 to run")
class PostgresEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("psql"):
            raise unittest.SkipTest("psql not found")
        cls.dbname = f"odoo_liberate_it_{os.getpid()}"
        cls.tmp = tempfile.mkdtemp()
        cls.zip_path = os.path.join(cls.tmp, "backup.zip")
        with zipfile.ZipFile(cls.zip_path, "w") as zf:
            zf.writestr("dump.sql", DUMP_SQL)
            zf.writestr("filestore/ab/abcdef", b"attachment")
        cls.filestore = os.path.join(cls.tmp, "filestore", cls.dbname)
        cls.first_run = cls.cli(cls.zip_path, "--filestore-dest", cls.filestore)

    @classmethod
    def tearDownClass(cls):
        cls.sql(f'DROP DATABASE IF EXISTS "{cls.dbname}" WITH (FORCE)', dbname="postgres")
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def cli(cls, *args, expect_ok=True):
        env = dict(os.environ, PYTHONPATH=SRC)
        result = subprocess.run(
            [sys.executable, "-m", "odoo_liberate.cli", "-d", cls.dbname, *args],
            env=env, capture_output=True, text=True, check=False,
        )
        if expect_ok and result.returncode != 0:
            raise AssertionError(f"odoo-liberate failed:\n{result.stdout}\n{result.stderr}")
        return result

    @classmethod
    def sql(cls, query, dbname=None):
        result = subprocess.run(
            ["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", dbname or cls.dbname, "-c", query],
            capture_output=True, text=True, check=True,
        )
        return [line for line in result.stdout.splitlines() if line]

    def states(self):
        return dict(row.split("|") for row in self.sql("SELECT name, state FROM ir_module_module"))

    def test_1_restore_creates_database_with_c_collation(self):
        self.assertIn("Creating database", self.first_run.stdout)
        self.assertEqual(self.sql(f"SELECT datcollate FROM pg_database WHERE datname = '{self.dbname}'", "postgres"), ["C"])

    def test_1_restore_errors_are_summarized(self):
        out = self.first_run.stdout
        self.assertIn("expected error(s)", out)
        self.assertNotIn("other error(s)", out, out)

    def test_1_unaccent_index_restored(self):
        (indexdef,) = self.sql("SELECT indexdef FROM pg_indexes WHERE indexname = 'account_move__name_index'")
        self.assertIn("unaccent(", indexdef)
        self.assertEqual(self.sql("SELECT provolatile FROM pg_proc WHERE proname = 'unaccent' AND pronargs = 1"), ["i"])

    def test_1_filestore_copied(self):
        self.assertTrue(os.path.isfile(os.path.join(self.filestore, "ab", "abcdef")))

    def test_2_modules(self):
        states = self.states()
        for name in ("base", "account", "acme_custom"):
            self.assertEqual(states[name], "installed", name)
        # Enterprise, cloud-only LGPL (via dependency and via the Community list), and a custom
        # module that depends on Enterprise.
        for name in ("account_accountant", "account_online_synchronization", "account_online_payment",
                     "hw_drivers", "acme_accountant_ext"):
            self.assertEqual(states[name], "uninstalled", name)

    def test_2_views_menus_crons(self):
        self.assertEqual(self.sql("SELECT id || ':' || active FROM ir_ui_view ORDER BY id"), ["1:true", "2:false"])
        self.assertEqual(self.sql("SELECT id || ':' || active FROM ir_ui_menu ORDER BY id"), ["1:true", "2:false"])
        self.assertEqual(self.sql("SELECT id || ':' || active FROM ir_cron ORDER BY id"), ["1:true", "2:false", "3:false"])

    def test_2_view_modes(self):
        self.assertEqual(self.sql("SELECT view_mode FROM ir_act_window ORDER BY id"), ["list,form", "list"])
        self.assertEqual(self.sql("SELECT view_mode FROM ir_act_window_view"), ["list"])

    def test_2_security_untouched_by_default(self):
        self.assertEqual(self.sql("SELECT password FROM res_users"), ["cloud-hash"])

    def test_3_refuses_to_restore_over_existing_database(self):
        result = self.cli(self.zip_path, expect_ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists and is not empty", result.stdout)

    def test_4_rescrub_after_update(self):
        # What `odoo -u all` can leave behind: a cloud-only module re-queued, a Community one pending.
        self.sql("UPDATE ir_module_module SET state = 'to upgrade' WHERE name IN ('account_online_payment', 'account')")
        out = self.cli("--scrub-only").stdout
        self.assertIn("Marked 1 module(s) uninstalled: account_online_payment", out)
        self.assertIn("account (to upgrade)", out)
        self.assertEqual(self.states()["account"], "to upgrade")

        self.sql("UPDATE ir_module_module SET state = 'installed' WHERE name = 'account'")
        self.assertIn("Nothing left to clean up", self.cli("--scrub-only").stdout)


if __name__ == "__main__":
    unittest.main()
