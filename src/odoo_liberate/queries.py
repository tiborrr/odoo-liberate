"""
Configuration file for Odoo Liberate.

This file makes it easy to add new Enterprise modules, view modes, or custom SQL queries 
to ensure they are cleaned up during the migration process. Contributions are welcome!
"""

# Add any Enterprise-exclusive view modes here.
# These will be stripped from window actions and deleted from view bindings.
UNSUPPORTED_VIEW_MODES = [
    "grid",
    "gantt",
    "cohort",
    "map",
]

# Add any specific Enterprise modules that must be uninstalled here.
# You rarely need this. By default odoo-liberate uninstalls:
#   - every module with license = 'OEEL-1' (Enterprise);
#   - every module written by Odoo (see ODOO_AUTHORS) that Odoo Community does not ship, using the
#     bundled list in community_modules/<version>.txt for the detected version. This catches Odoo
#     Online modules that carry an LGPL-3 license but are not in Community (account_online_payment,
#     ai_fields, hw_drivers, ...);
#   - every module that (transitively) depends on one of the above.
# If you find a module that breaks Community Edition but isn't caught by any of these, add it here.
UNSUPPORTED_MODULES = [
    # e.g., 'studio_customization',
]

# Module authors that mark a module as Odoo's own. Only these are uninstalled for being absent
# from the Community module list, so custom modules from other authors are never touched
# (pass --addons-path to check those against what is really on disk).
ODOO_AUTHORS = [
    "Odoo S.A.",
    "Odoo SA",
    "Odoo",
]

# Add any raw SQL queries here that need to be executed during the scrub phase.
# These will run after the modules and views are deactivated.
CUSTOM_CLEANUP_QUERIES = [
    # e.g., "DELETE FROM ir_actions_server WHERE state = 'code' AND name ILIKE '%enterprise%';",
]

# Run before restoring an Odoo Online dump. Odoo Online's unaccent() is IMMUTABLE, so its
# dump contains trigram indexes on public.unaccent(...). A stock PostgreSQL unaccent() is
# STABLE and those CREATE INDEX statements fail ("functions in index expression must be
# marked IMMUTABLE"); Odoo then also warns "PostgreSQL function 'unaccent' is present but
# not immutable". Needs a superuser (the default POSTGRES_USER of the postgres image is one).
UNACCENT_PREPARE_QUERIES = [
    "CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public;",
    "ALTER FUNCTION public.unaccent(text) IMMUTABLE;",
]

# Regexes for psql restore errors that are expected for Odoo Online dumps and safe to ignore:
# pgvector (AI embeddings), Odoo Online database roles and pg_dump meta-commands that an older
# psql does not know. Anything else is reported to the user.
EXPECTED_RESTORE_ERRORS = [
    r'extension "vector"',
    r'type "(public\.)?vector" does not exist',
    r'ai_embedding',
    r'role ".*" does not exist',
    r'must be owner of extension',
    r'invalid command \\(un)?restrict',
]

# These queries reset all active user passwords to 'admin' and disable 2FA
# so you don't get locked out of your locally restored database.
SECURITY_CLEANUP_QUERIES = [
    "UPDATE res_users SET totp_secret = NULL;",
    "UPDATE res_users SET password = '$pbkdf2-sha512$600000$AUCI8d4bwzgn5DyHkNL6Xw$e1eoVpdBgac61IcS0G.ahpEqaWI4JPcX3xIxl7MbGXpgXjaaLEGTPTHgsDbYijgqGeawW8.6kmkcxFeH5O53Dg' WHERE login NOT IN ('public', 'portaltemplate', '__system__');"
]
