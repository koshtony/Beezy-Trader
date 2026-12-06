"""Copy every row from the SQLite database into PostgreSQL, keeping ids and timestamps.

Run with the PostgreSQL settings in the environment (DATABASE_URL, or its parts such as PGHOST and
POSTGRES_PASSWORD). The source is the SQLite file the site used before (or --from FILE). PostgreSQL gets the
same schema first (migrate), then each table is copied in dependency order inside one transaction: a failure
leaves PostgreSQL as it was. Row counts are compared at the end.

Not copied: content types and permissions (migrate creates them; permission links are matched by name),
sessions (people sign in again) and the admin log.
"""

from contextlib import contextmanager
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connections, models, transaction
from django.db.migrations.executor import MigrationExecutor

SOURCE = "sqlite_source"
SKIP = {"contenttypes.contenttype", "auth.permission", "sessions.session", "admin.logentry"}
BATCH = 2000


def ordered(models_: list) -> list:
    """Models with everything they point to first."""
    pending, out = list(models_), []
    while pending:
        ready = [m for m in pending if all(
            f.related_model in out or f.related_model is m or f.related_model not in pending
            for f in m._meta.concrete_fields if f.is_relation and f.related_model)]
        if not ready:
            raise CommandError("Circular foreign keys: " + ", ".join(m._meta.label for m in pending))
        out += ready
        pending = [m for m in pending if m not in ready]
    return out


@contextmanager
def keep_timestamps(models_: list):
    """bulk_create would stamp auto_now / auto_now_add fields with the current time; keep the stored ones."""
    changed = []
    for m in models_:
        for f in m._meta.concrete_fields:
            if getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False):
                changed.append((f, f.auto_now, f.auto_now_add))
                f.auto_now = f.auto_now_add = False
    try:
        yield
    finally:
        for f, now, now_add in changed:
            f.auto_now, f.auto_now_add = now, now_add


class Command(BaseCommand):
    help = "Copy all data from the SQLite database into the PostgreSQL database in DATABASE_URL / PG* settings."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="source", help="SQLite file to copy (default: the site's SQLite database)")
        parser.add_argument("--replace", action="store_true",
                            help="Empty the PostgreSQL tables first. Without it they must be empty.")

    def handle(self, *args, **opts):
        target = connections["default"]
        if target.vendor != "postgresql":
            raise CommandError("PostgreSQL isn't configured: set DATABASE_URL (or PGHOST, PGPORT, POSTGRES_DB, "
                               "POSTGRES_USER, POSTGRES_PASSWORD) and run this again.")
        path = Path(opts["source"] or getattr(settings, "SQLITE_DATABASE", {}).get("NAME", ""))
        if not path.is_file():
            raise CommandError(f"No SQLite database at {path}")
        connections.settings[SOURCE] = connections.configure_settings({
            "default": connections.settings["default"],
            SOURCE: {"ENGINE": "django.db.backends.sqlite3", "NAME": str(path), "OPTIONS": {"timeout": 30}},
        })[SOURCE]
        source = connections[SOURCE]
        executor = MigrationExecutor(source)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            raise CommandError(f"{path} isn't fully migrated: run `manage.py migrate` against it first.")

        self.stdout.write(f"From {path}\nTo   postgresql://{target.settings_dict['HOST']}:{target.settings_dict['PORT']}/"
                          f"{target.settings_dict['NAME']}")
        call_command("migrate", database="default", interactive=False, verbosity=0)

        todo = ordered([m for m in apps.get_models()
                        if m._meta.managed and not m._meta.proxy and m._meta.label_lower not in SKIP])
        through = [f.remote_field.through for m in todo for f in m._meta.local_many_to_many
                   if f.remote_field.through._meta.auto_created]
        busy = [m._meta.label for m in todo if m._default_manager.using("default").exists()]
        if busy and not opts["replace"]:
            raise CommandError("PostgreSQL already has data in " + ", ".join(busy) + ". Use --replace to empty it first.")

        counts = []
        with transaction.atomic(using="default"), keep_timestamps(todo):
            if busy:
                tables = ", ".join(target.ops.quote_name(m._meta.db_table) for m in todo + through)
                with target.cursor() as c:
                    c.execute(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
            for m in todo:
                counts.append((m, self._copy(m)))
            for t in through:
                counts.append((t, self._copy_links(t)))
            with target.cursor() as c:
                for sql in target.ops.sequence_reset_sql(no_style(), todo + through):
                    c.execute(sql)

        width = max(len(m._meta.label) for m, _ in counts)
        bad = []
        for m, n in counts:
            there = m._default_manager.using("default").count()
            ok = there == n
            bad += [] if ok else [m._meta.label]
            if n or not ok:
                self.stdout.write(f"  {m._meta.label:<{width}} {n:>9,} copied{'' if ok else f'  ✗ {there:,} in PostgreSQL'}")
        if bad:
            raise CommandError("Row counts differ for " + ", ".join(bad))
        self.stdout.write(self.style.SUCCESS(f"Copied {sum(n for _, n in counts):,} rows; every table matches."))

    def _copy(self, model) -> int:
        fields = [f.attname for f in model._meta.concrete_fields]
        rows = model._default_manager.using(SOURCE).order_by("pk").values_list(*fields)
        n, batch = 0, []
        for row in rows.iterator(chunk_size=BATCH):
            obj = model(**dict(zip(fields, row)))
            batch.append(obj)
            if len(batch) >= BATCH:
                model._default_manager.using("default").bulk_create(batch)
                n, batch = n + len(batch), []
        if batch:
            model._default_manager.using("default").bulk_create(batch)
            n += len(batch)
        self.stdout.write(f"  {model._meta.label}: {n:,}", ending="\r")
        return n

    def _copy_links(self, through) -> int:
        """Many-to-many links; those pointing at permissions are matched by app, model and codename."""
        from django.contrib.auth.models import Permission

        fk = [f for f in through._meta.concrete_fields if isinstance(f, models.ForeignKey)]
        rows = list(through.objects.using(SOURCE).values_list(*[f.attname for f in fk]))
        if not rows:
            return 0
        perm_map = {}
        if any(f.related_model is Permission for f in fk):
            key = lambda qs: {p.pk: (p.content_type.app_label, p.content_type.model, p.codename)
                              for p in qs.select_related("content_type")}
            new = {v: k for k, v in key(Permission.objects.using("default")).items()}
            perm_map = {old: new.get(name) for old, name in key(Permission.objects.using(SOURCE)).items()}
        links = []
        for row in rows:
            values = {}
            for f, v in zip(fk, row):
                values[f.attname] = perm_map.get(v) if f.related_model is Permission else v
            if all(v is not None for v in values.values()):
                links.append(through(**values))
        through.objects.using("default").bulk_create(links, batch_size=BATCH)
        return len(links)
