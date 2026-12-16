import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from importlib import resources

from . import __version__
from .queries import (
    CUSTOM_CLEANUP_QUERIES,
    EXPECTED_RESTORE_ERRORS,
    ODOO_AUTHORS,
    SECURITY_CLEANUP_QUERIES,
    UNACCENT_PREPARE_QUERIES,
    UNSUPPORTED_MODULES,
    UNSUPPORTED_VIEW_MODES,
)

# Module states Odoo leaves behind when an update could not finish a module.
PENDING_STATES = ('to install', 'to upgrade', 'to remove')

COMMUNITY_MODULES = resources.files(__package__).joinpath('community_modules')


def sql_literal(value):
    """Quotes a value as a SQL string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def sql_list(values):
    """Formats values as a comma-separated list of SQL string literals."""
    return ", ".join(sql_literal(v) for v in sorted(set(values)))


def sql_identifier(value):
    """Quotes a value as a SQL identifier."""
    return '"' + str(value).replace('"', '""') + '"'


def _psql_cmd(db_kwargs, *extra, dbname=None):
    cmd = ['psql', *extra]
    if db_kwargs.get('host'):
        cmd.extend(['-h', db_kwargs['host']])
    if db_kwargs.get('port'):
        cmd.extend(['-p', str(db_kwargs['port'])])
    if db_kwargs.get('user'):
        cmd.extend(['-U', db_kwargs['user']])
    cmd.extend(['-d', dbname or db_kwargs['dbname']])
    return cmd


def _psql_env(db_kwargs):
    env = os.environ.copy()
    if db_kwargs.get('password'):
        env['PGPASSWORD'] = db_kwargs['password']
    return env


def run_psql_command(db_kwargs, sql_query, verbose=True, fatal=True, dbname=None):
    """Executes a SQL query against the specified PostgreSQL database using the psql CLI.

    Returns the output rows (unaligned, tuples only) as a list of strings, or None
    if the query failed and ``fatal`` is False.
    """
    cmd = _psql_cmd(db_kwargs, '-q', '-A', '-t', '-X', '-v', 'ON_ERROR_STOP=1', dbname=dbname)

    if verbose:
        print(f"Executing: {sql_query.strip().splitlines()[0][:60]}...")

    try:
        result = subprocess.run(cmd, input=sql_query.encode('utf-8'), env=_psql_env(db_kwargs), check=True, capture_output=True)
    except FileNotFoundError:
        print("Error: `psql` was not found in your PATH.")
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        print(f"Error executing SQL: {e.stderr.decode('utf-8')}")
        if fatal:
            sys.exit(1)
        return None
    return [line for line in result.stdout.decode('utf-8').splitlines() if line.strip()]


def ensure_empty_database(db_kwargs):
    """Creates the target database if needed and refuses to restore over an existing Odoo database.

    New databases are created the way Odoo creates them: UTF8, from template0, with the
    bytewise "C" collation (Odoo 19 relies on it for parent_path range searches).
    """
    dbname = db_kwargs['dbname']
    exists = run_psql_command(
        db_kwargs, f"SELECT 1 FROM pg_database WHERE datname = {sql_literal(dbname)};",
        verbose=False, dbname='postgres')
    if not exists:
        print(f"Creating database {dbname}...")
        run_psql_command(
            db_kwargs,
            f"CREATE DATABASE {sql_identifier(dbname)} ENCODING 'unicode' LC_COLLATE 'C' TEMPLATE template0;",
            verbose=False, dbname='postgres')
        return

    has_tables = run_psql_command(
        db_kwargs, "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' LIMIT 1;", verbose=False)
    if has_tables:
        print(f"Error: database {dbname} already exists and is not empty. Restore into a new database name, "
              f"or drop it first (e.g. `dropdb {dbname}`), or use --scrub-only to clean it in place.")
        sys.exit(1)


def classify_restore_errors(stderr_text):
    """Splits psql error lines into (expected, unexpected) lists."""
    expected, unexpected = [], []
    for line in stderr_text.splitlines():
        if not re.search(r'\b(ERROR|error):', line):
            continue
        message = re.sub(r'^psql:[^:]*:\d+:\s*', '', line).strip()
        if any(re.search(pattern, message) for pattern in EXPECTED_RESTORE_ERRORS):
            expected.append(message)
        else:
            unexpected.append(message)
    return expected, unexpected


def run_pg_restore(db_kwargs, dump_path):
    """Restores a SQL dump file into the specified PostgreSQL database."""
    print(f"Restoring dump.sql into database {db_kwargs['dbname']} (this can take a few minutes)...")
    cmd = _psql_cmd(db_kwargs, '-q', '-X', '-o', os.devnull, '-f', dump_path)

    try:
        result = subprocess.run(cmd, env=_psql_env(db_kwargs), capture_output=True, check=False)
    except FileNotFoundError:
        print("Error: `psql` was not found in your PATH.")
        sys.exit(1)
    if result.returncode != 0:
        print(f"Error during restore: {result.stderr.decode('utf-8', 'replace')}")
        sys.exit(1)

    expected, unexpected = classify_restore_errors(result.stderr.decode('utf-8', 'replace'))
    print("Database restore completed.")
    if expected:
        print(f"  Ignored {len(expected)} expected error(s) from Odoo Online-only features "
              "(pgvector / AI embeddings, Odoo Online roles, newer pg_dump meta-commands).")
    if unexpected:
        print(f"  Warning: {len(unexpected)} other error(s) during restore; review them:")
        for message in unexpected[:20]:
            print(f"    {message}")
        if len(unexpected) > 20:
            print(f"    ... and {len(unexpected) - 20} more")


def prepare_unaccent(db_kwargs):
    """Creates `unaccent` and marks it IMMUTABLE before the restore.

    Odoo Online marks `unaccent` IMMUTABLE so its trigram indexes can use it. A stock
    PostgreSQL extension is only STABLE, which makes every `CREATE INDEX ... unaccent(...)`
    in the dump fail ("functions in index expression must be marked IMMUTABLE"). Doing
    this first lets the dump's `CREATE EXTENSION IF NOT EXISTS unaccent` become a no-op
    and the indexes restore as-is. Requires a superuser (or the extension owner).
    """
    for query in UNACCENT_PREPARE_QUERIES:
        if run_psql_command(db_kwargs, query, verbose=False, fatal=False) is None:
            print("Warning: could not make unaccent() IMMUTABLE (needs a PostgreSQL superuser). The restore "
                  "will continue, but indexes using public.unaccent(...) will fail; see the README.")
            return False
    print("Prepared an IMMUTABLE unaccent() so Odoo's trigram indexes restore as they were.")
    return True


def major_version(latest_version):
    """'19.0.1.3' -> '19.0'; 'saas~18.4.1.3' -> 'saas~18.4'; None if unknown."""
    match = re.match(r'^((?:saas~)?\d+\.\d+)', latest_version or '')
    return match.group(1) if match else None


def bundled_versions():
    """Returns the Odoo versions that have a bundled Community module list."""
    return sorted(entry.name[:-4] for entry in COMMUNITY_MODULES.iterdir() if entry.name.endswith('.txt'))


def load_community_modules(version):
    """Returns the bundled set of Odoo Community module names for a major version, or None."""
    if not version or version not in bundled_versions():
        return None
    text = COMMUNITY_MODULES.joinpath(f'{version}.txt').read_text(encoding='utf-8')
    return {line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')}


def detect_community_modules(db_kwargs):
    """Detects the database's Odoo version and returns (version, bundled community modules or None)."""
    rows = run_psql_command(
        db_kwargs, "SELECT latest_version FROM ir_module_module WHERE name = 'base';", verbose=False)
    version = major_version(rows[0] if rows else None)
    modules = load_community_modules(version)
    if modules:
        print(f"Detected Odoo {version}; checking modules against the {len(modules)} modules shipped with Community {version}.")
    else:
        known = bundled_versions()
        print(f"Detected Odoo {version or 'unknown version'}; no bundled Community module list "
              f"(available: {', '.join(known)}). Falling back to the license and dependency checks; "
              "pass --addons-path for an exact check.")
    return version, modules


def read_addons_path(addons_path):
    """Returns the set of module names found in a comma-separated addons path, or None."""
    if not addons_path:
        return None

    modules = set()
    for directory in addons_path.split(','):
        directory = directory.strip()
        if not directory:
            continue
        if not os.path.isdir(directory):
            print(f"Error: addons path {directory} is not a directory.")
            sys.exit(1)
        for name in os.listdir(directory):
            if os.path.isfile(os.path.join(directory, name, '__manifest__.py')):
                modules.add(name)

    if 'base' not in modules:
        print("Error: --addons-path does not contain 'base'. Include Odoo's own addons directory "
              "(e.g. /usr/lib/python3/dist-packages/odoo/addons) as well as your extra addons.")
        sys.exit(1)
    return modules


def build_uninstall_query(community_modules=None, available_modules=None):
    """Builds the query that marks unsupported modules, and everything depending on them, uninstalled.

    Seeds:
    - every OEEL-1 (Enterprise) module and UNSUPPORTED_MODULES;
    - modules written by Odoo that Community does not ship (``community_modules``, the bundled
      list for the detected version). Odoo Online carries LGPL-3 modules that are not in
      Community (account_online_payment, ai_fields, hw_drivers, ...); custom modules by other
      authors are never touched by this rule;
    - with ``available_modules`` (from --addons-path): any module not on disk, whatever its author.
    The dependency cascade then catches every module that needs one of them. Leaving any of these
    installed makes `odoo -u all` re-queue them, which ends in "Some modules have inconsistent states".
    """
    live = "state NOT IN ('uninstalled', 'uninstallable')"
    seeds = ["license = 'OEEL-1'"]
    if UNSUPPORTED_MODULES:
        seeds.append(f"name IN ({sql_list(UNSUPPORTED_MODULES)})")
    if community_modules:
        seeds.append(f"({live} AND author IN ({sql_list(ODOO_AUTHORS)}) AND name NOT IN ({sql_list(community_modules)}))")
    if available_modules:
        seeds.append(f"({live} AND name NOT IN ({sql_list(available_modules)}))")

    return f"""WITH RECURSIVE doomed(name) AS (
    SELECT name FROM ir_module_module WHERE {' OR '.join(seeds)}
  UNION
    SELECT m.name FROM ir_module_module m
    JOIN ir_module_module_dependency d ON d.module_id = m.id
    JOIN doomed ON doomed.name = d.name
)
UPDATE ir_module_module SET state = 'uninstalled'
WHERE name IN (SELECT name FROM doomed) AND {live}
RETURNING name;"""


def build_scrub_queries(community_modules=None, available_modules=None, reset_security=False):
    """Returns the ordered list of SQL queries that strip Enterprise components."""
    queries = [
        # 1. Mark Enterprise / cloud-only modules (and their dependents) as uninstalled.
        #    This also resets such modules that `odoo -u all` left in 'to install'/'to upgrade'.
        build_uninstall_query(community_modules, available_modules),
        # 2. Deactivate views for uninstalled modules (fixes KanbanArchParser and Owl errors)
        "UPDATE ir_ui_view SET active = false WHERE id IN (SELECT res_id FROM ir_model_data WHERE model = 'ir.ui.view' AND module IN (SELECT name FROM ir_module_module WHERE state = 'uninstalled'));",
        # 3. Deactivate menus for uninstalled modules
        "UPDATE ir_ui_menu SET active = false WHERE id IN (SELECT res_id FROM ir_model_data WHERE model = 'ir.ui.menu' AND module IN (SELECT name FROM ir_module_module WHERE state = 'uninstalled'));",
        # 4. Deactivate scheduled actions of uninstalled modules (online bank sync, OCR, follow-ups,
        #    AI embeddings, currency rates, ...). `odoo -u all` does not remove them and they keep
        #    firing against code that is no longer there.
        "UPDATE ir_cron SET active = false WHERE active AND id IN (SELECT res_id FROM ir_model_data WHERE model = 'ir.cron' AND module IN (SELECT name FROM ir_module_module WHERE state = 'uninstalled'));",
    ]

    # 5. Clean up Enterprise view modes from window actions
    for view_mode in UNSUPPORTED_VIEW_MODES:
        queries.append(f"UPDATE ir_act_window SET view_mode = REPLACE(view_mode, ',{view_mode}', '') WHERE view_mode ILIKE '%{view_mode}%';")
        queries.append(f"UPDATE ir_act_window SET view_mode = REPLACE(view_mode, '{view_mode},', '') WHERE view_mode ILIKE '%{view_mode}%';")

    # 6. Delete specific view mode bindings that force Enterprise views
    if UNSUPPORTED_VIEW_MODES:
        queries.append(f"DELETE FROM ir_act_window_view WHERE view_mode IN ({sql_list(UNSUPPORTED_VIEW_MODES)});")

    # 7. Run any custom cleanup queries provided by contributors
    queries.extend(CUSTOM_CLEANUP_QUERIES)

    # 8. Reset passwords and disable 2FA
    if reset_security:
        queries.extend(SECURITY_CLEANUP_QUERIES)
    return queries


def build_pending_select():
    """Selects modules stuck in a pending state, as 'name|state'."""
    return (f"SELECT name || '|' || state FROM ir_module_module "
            f"WHERE state IN ({sql_list(PENDING_STATES)}) ORDER BY name;")


def print_security_notice():
    print("\n" + "="*50)
    print("SECURITY NOTICE:")
    print("All user passwords have been automatically reset to 'admin'!")
    print("Two-Factor Authentication (2FA) has also been disabled.")
    print("="*50 + "\n")


def scrub_enterprise_artifacts(db_kwargs, reset_security=False, available_modules=None):
    """Runs the SQL queries necessary to strip Enterprise components. Safe to run repeatedly."""
    print("Scrubbing Enterprise artifacts from the database...")
    _, community_modules = detect_community_modules(db_kwargs)

    queries = build_scrub_queries(community_modules, available_modules, reset_security)
    uninstalled = run_psql_command(db_kwargs, queries[0], verbose=False)
    if uninstalled:
        print(f"Marked {len(uninstalled)} module(s) uninstalled: {', '.join(sorted(uninstalled))}")
    else:
        print("No Enterprise or cloud-only modules left to uninstall.")
    for query in queries[1:]:
        run_psql_command(db_kwargs, query, verbose=False)

    pending = run_psql_command(db_kwargs, build_pending_select(), verbose=False)
    print("Database scrubbing complete! Your database is ready for Odoo Community.")
    if pending:
        names = [row.partition('|')[0] for row in pending]
        listing = ', '.join(f"{name} ({state})" for name, _, state in (row.partition('|') for row in pending))
        print(f"Warning: {len(pending)} module(s) are still pending: {listing}. They are not Enterprise or "
              f"cloud-only, so let Odoo finish them: `odoo -u {','.join(names)} -d {db_kwargs['dbname']} --stop-after-init`.")

    if reset_security:
        print_security_notice()

    dbname = db_kwargs['dbname']
    if uninstalled:
        print("NEXT STEPS:")
        print(f"  1. odoo -u all -d {dbname} --stop-after-init")
        print(f"  2. odoo-liberate -d {dbname} --scrub-only   (same connection flags; cleans up anything the update re-queued)")
        print(f"  3. Test/staging copies only: odoo neutralize -d {dbname}")
    elif not pending:
        print("Nothing left to clean up. Restart Odoo and you're done "
              f"(test/staging copies only: `odoo neutralize -d {dbname}`).")


def main():
    parser = argparse.ArgumentParser(
        description="Odoo Liberate: Migrate Enterprise backups to Community Edition.",
        epilog="PostgreSQL connection settings can also come from the usual PGHOST/PGPORT/PGUSER/PGPASSWORD variables.")
    parser.add_argument("zip_path", help="Path to the Odoo backup ZIP file.", nargs='?')
    parser.add_argument("--version", action="version", version=f"odoo-liberate {__version__}")

    # DB arguments
    parser.add_argument("-d", "--dbname", help="Target database name (created if it does not exist)", required=True)
    parser.add_argument("-U", "--user", help="PostgreSQL user")
    parser.add_argument("-W", "--password", help="PostgreSQL password")
    parser.add_argument("-H", "--host", help="PostgreSQL host")
    parser.add_argument("-p", "--port", help="PostgreSQL port")

    # Filestore arguments
    parser.add_argument("--filestore-dest", help="Destination path to copy the filestore (e.g., /var/lib/odoo/filestore/db_name)")

    # Modes
    parser.add_argument("--scrub-only", action="store_true",
                        help="Skip extraction and restore, only run the scrubbing SQL queries. Run it again after `odoo -u all`.")
    parser.add_argument("--security-only", action="store_true", help="Skip everything and ONLY run the security reset queries.")

    # Advanced
    parser.add_argument("--addons-path",
                        help="Only needed for databases with custom modules: comma-separated addons directories of the "
                             "target Odoo (Odoo's own addons dir included). Any installed module not found there is uninstalled too.")
    parser.add_argument("--no-immutable-unaccent", action="store_true",
                        help="Do not create an IMMUTABLE unaccent() before restoring (trigram indexes using it will then fail to restore).")
    parser.add_argument("--reset-security", action="store_true", help="Automatically reset all user passwords to 'admin' and disable 2FA.")

    args = parser.parse_args()

    db_kwargs = {
        'dbname': args.dbname,
        'user': args.user,
        'password': args.password,
        'host': args.host,
        'port': args.port
    }

    if args.security_only:
        print("Running security reset only...")
        for query in SECURITY_CLEANUP_QUERIES:
            run_psql_command(db_kwargs, query)
        print_security_notice()
        sys.exit(0)

    available_modules = read_addons_path(args.addons_path)

    if args.scrub_only:
        scrub_enterprise_artifacts(db_kwargs, reset_security=args.reset_security, available_modules=available_modules)
        sys.exit(0)

    if not args.zip_path:
        print("Error: zip_path is required unless --scrub-only or --security-only is specified.")
        parser.print_help()
        sys.exit(1)

    if not os.path.exists(args.zip_path):
        print(f"Error: File {args.zip_path} does not exist.")
        sys.exit(1)

    print(f"Extracting {args.zip_path}...")
    with tempfile.TemporaryDirectory() as tmpdirname:
        try:
            with zipfile.ZipFile(args.zip_path, 'r') as zip_ref:
                zip_ref.extractall(tmpdirname)
        except zipfile.BadZipFile:
            print("Error: Invalid zip file.")
            sys.exit(1)

        dump_path = os.path.join(tmpdirname, 'dump.sql')
        filestore_src = os.path.join(tmpdirname, 'filestore')

        if not os.path.exists(dump_path):
            print("Error: dump.sql not found inside the zip archive.")
            sys.exit(1)

        # 1. Restore Database
        ensure_empty_database(db_kwargs)
        if not args.no_immutable_unaccent:
            prepare_unaccent(db_kwargs)
        run_pg_restore(db_kwargs, dump_path)

        # 2. Copy Filestore
        if os.path.exists(filestore_src):
            if args.filestore_dest:
                print(f"Copying filestore to {args.filestore_dest}...")
                os.makedirs(args.filestore_dest, exist_ok=True)
                shutil.copytree(filestore_src, args.filestore_dest, dirs_exist_ok=True)
                print("Filestore copy completed.")
            else:
                print("Warning: the backup contains a filestore (attachments) but --filestore-dest was not given, so it "
                      f"was NOT copied. Copy the zip's filestore/ folder to <odoo data_dir>/filestore/{args.dbname} "
                      f"yourself (e.g. `unzip {args.zip_path} 'filestore/*' -d /tmp/fs`).")
        else:
            print("Warning: No 'filestore' directory found in the backup zip.")

        # 3. Scrub Enterprise Artifacts
        scrub_enterprise_artifacts(db_kwargs, reset_security=args.reset_security, available_modules=available_modules)

if __name__ == "__main__":
    main()
