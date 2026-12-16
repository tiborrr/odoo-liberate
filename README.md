# Odoo Liberate

A zero-dependency CLI tool to migrate Odoo Enterprise databases to Community Edition.

## Why this exists

When you restore an Odoo Enterprise backup on an Odoo Community instance, the database retains proprietary artifacts (like Enterprise-exclusive views, menus, modules, and `grid`/`gantt` view modes). Because the Community Edition doesn't have the source code to render these, the Odoo web client crashes with `OwlError` and `KanbanArchParser` tracebacks when you navigate the UI.

`odoo-liberate` automates the process of extracting the backup, restoring the database, copying the filestore, and most importantly, scrubbing these Enterprise (and Odoo Online-only) artifacts directly from the database using SQL queries, so your instance can boot properly on Community Edition.

## Requirements
- Python 3.10+ (the same minimum as Odoo 17–19)
- `psql` available in your system's PATH

## Installation

You can run `odoo-liberate` directly using `uv`:

```bash
uv tool install .
```
Or run it without installing using:
```bash
uv run odoo-liberate
```

## Usage

The defaults are meant to give the best result without extra flags. A full migration is three commands:

```bash
# 1. Restore + scrub (creates the database, copies the filestore)
odoo-liberate backup.zip -d my_database -U my_db_user -W my_password --filestore-dest /var/lib/odoo/filestore/my_database

# 2. Let Odoo's ORM finalize the removal of the Enterprise modules
odoo -u all -d my_database --stop-after-init

# 3. Scrub again: cleans up anything the update re-queued (prints "Nothing left to clean up" when done)
odoo-liberate -d my_database -U my_db_user -W my_password --scrub-only
```

Connection settings can also come from the usual `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD` environment variables.

Step 1 does all of this automatically:
1. Extracts `backup.zip` to a temporary directory.
2. Creates `my_database` the way Odoo does (UTF8, `C` collation). It refuses to restore over an existing, non-empty database.
3. Makes `unaccent()` `IMMUTABLE`, like Odoo Online does, so the dump's trigram indexes restore (see Troubleshooting #4).
4. Restores `dump.sql`, ignoring and summarizing the errors that are expected for Odoo Online dumps (pgvector/AI, roles) and listing any others.
5. Copies the `filestore/` directory to `--filestore-dest` (it warns if you leave this out).
6. Detects the Odoo version and scrubs the database:
   - uninstalls every Enterprise (`OEEL-1`) module;
   - uninstalls Odoo's own modules that Odoo Community does not ship, using the bundled module list for that version (17.0, 18.0 and 19.0). This catches Odoo Online modules with an LGPL-3 license that are not in Community, such as `account_online_payment`, `ai_fields` or `hw_drivers`;
   - uninstalls every module that depends on one of those;
   - deactivates their views, menus and scheduled actions (online bank sync, invoice OCR, follow-ups, AI embeddings, ...), and strips Enterprise view modes (`grid`, `gantt`, `cohort`, `map`).

Without this, `odoo -u all` puts such modules back into `to install`/`to upgrade` and Odoo logs *"Some modules have inconsistent states"*. If that ever happens anyway, step 3 resets them. Modules that *are* in Community but still pending are left alone, and the tool tells you which `odoo -u` command finishes them.

**Test or staging copies only:** neutralize the database so it cannot send mail, run scheduled actions, or talk to payment providers and bank sync. Never do this on the database you will use in production.

```bash
odoo neutralize -d my_database
# Docker: docker compose run --rm <odoo-service> odoo neutralize -d my_database
```

### Databases with custom modules (Odoo.sh)

Odoo Online databases only contain Odoo's own modules, so the defaults are enough. Custom modules by other authors are never uninstalled automatically. If yours are not available on the new server and you want them removed too, pass the target's full addons path (Odoo's own addons dir included):

```bash
odoo-liberate backup.zip -d my_database --addons-path /usr/lib/python3/dist-packages/odoo/addons,/mnt/extra-addons
```

### Security Reset (Fixing Administrator Lockouts)

To reset all passwords to `admin` and disable 2FA, for local test copies, append `--reset-security` to a restore or `--scrub-only` run. On an already migrated database, run just the reset:

```bash
odoo-liberate -d my_database -U my_db_user -W my_password --security-only
```

## Troubleshooting & Common Pitfalls

When restoring cloud backups locally, you might run into a few common gotchas that this tool cannot automatically fix for you. Here is how to resolve them:

### 1. "Too many login failures" (Rate Limiting)
If you try to log into the restored database with the wrong password too many times, Odoo will lock you out. Since it's a restored database, your local `.env` default passwords (like `admin`) might not work.
**Fix**: Simply restart your Odoo web container/server. The rate-limit cache is cleared on restart, allowing you to try again.

### 2. Administrator Lockouts (Passwords & 2FA)
When restoring a cloud backup, you usually inherit the cloud's secure passwords and Two-Factor Authentication configurations, which would lock you out locally.
**Fix**: You can bypass this using `odoo-liberate --security-only` as described above, or by appending `--reset-security` to your initial migration command.

### 3. `psql` Restoration Errors (`relation does not exist`)
When `odoo-liberate` restores the `dump.sql`, you will see some `ERROR:` messages in the console (e.g. `extension "vector" is not available`, `relation "public.ai_embedding" does not exist`, or `role "odoo" does not exist`).
**Fix**: This is expected. Odoo Online uses `pgvector` for its AI features (`ai_embedding`) and its own database roles, which a standard PostgreSQL image lacks. The restore deliberately keeps going past these errors and restores all the standard tables; the AI modules are Enterprise-only and get uninstalled by the scrub anyway. You can safely ignore them.

### 4. `functions in index expression must be marked IMMUTABLE` (unaccent indexes)
Odoo Online marks PostgreSQL's `unaccent()` as `IMMUTABLE` and builds trigram indexes on `public.unaccent(...)` (about 14 in a typical accounting database, e.g. `account_move__name_index`). A stock PostgreSQL `unaccent()` is only `STABLE`, so those `CREATE INDEX` statements fail on restore and Odoo later warns *"PostgreSQL function 'unaccent' is present but not immutable, therefore trigram indexes may not be effective"*.

**Fix**: `odoo-liberate` handles this by default: before restoring it runs `CREATE EXTENSION IF NOT EXISTS unaccent` and `ALTER FUNCTION public.unaccent(text) IMMUTABLE`, so the indexes restore as they were. This needs a PostgreSQL superuser (the `POSTGRES_USER` of the official `postgres` Docker image is one); without it you get a warning and the restore continues. Pass `--no-immutable-unaccent` to skip it.

If you restored without this, fix it afterwards as a superuser and let Odoo recreate the indexes:

```sql
ALTER FUNCTION public.unaccent(text) IMMUTABLE;
-- Odoo only creates an index when its name is missing, so drop the plain ones it made instead:
SELECT format('DROP INDEX %I;', indexname) FROM pg_indexes
WHERE schemaname = 'public' AND indexdef LIKE '%gin_trgm_ops%' AND indexdef NOT LIKE '%unaccent(%';
-- run the generated statements, then: odoo -u all -d my_database --stop-after-init
```

## Development

Tests use only the standard library:

```bash
python3 -m unittest discover -s tests -v
```

The end-to-end tests in `tests/test_integration.py` restore a small fake Odoo Online backup into a real PostgreSQL and check the result. They run in CI against PostgreSQL 18; locally, point them at a server where the user is a superuser:

```bash
ODOO_LIBERATE_PG_TESTS=1 PGHOST=127.0.0.1 PGPORT=5432 PGUSER=odoo PGPASSWORD=... \
  python3 -m unittest tests.test_integration -v
```

The bundled Community module lists (`src/odoo_liberate/community_modules/<version>.txt`) are generated from `odoo/odoo` and `odoo/design-themes`. Refresh them, or add a new Odoo version, with:

```bash
scripts/update_community_modules.sh 17.0 18.0 19.0
```

The *Update Community module lists* workflow does this on the 1st of every month and opens a PR when Odoo added or removed modules; merge it and cut a patch release.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for a guide on how to add new modules, view modes, or custom SQL queries to make the database scrubbing process even more robust.
