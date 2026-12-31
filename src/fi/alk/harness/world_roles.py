"""The roles a world's database gives the world's door and each world, and what the seed may not leave behind.

Process isolation gives each world's processes a login role of their own; the door, which keeps the call log grading
reads, gets one more. The runtime makes and grants them (`process_runtime`); this module names them, says what the door
may do on the harness's tables, and checks a seed for a way around them."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from .bundle_v2 import EnvironmentBundleV2, ProcessUser, SourceProcess
from .contract import LocalHttpAuth, configured_variable
from .mcp_servers import READER_ROLE
from .secrets import CONTROLLER_CONNECTION_NAMES, controller_name_reserved

# The world's door (`svc-door`) reaches the database through a role of its own, in this group: a member of the world
# group, so it changes the world's rows as the agent's tools do, and the only one with rights on the harness's tables.
DOOR_ROLE_GROUP = "alk_door"
WORLD_ROLE_GROUP = "alk_world_tools"
# Each world's own login role, and its door's, named by the world's index after these.
WORLD_ROLE_PREFIX = "alk_w"
DOOR_ROLE_PREFIX = "alk_d"
# World N's store role: reads and resets the world's rows for the harness past their row security, with the world
# group's rights and nothing more; never the agent's tools' role.
STORE_ROLE_PREFIX = "alk_s"
# World N's log reader: in no world group and running no world SQL, it alone reads the harness's log and marker for
# the harness (a check's events, a reset's sentinel), pinned and read-only.
LOG_ROLE_PREFIX = "alk_l"
LOG_ROLE_GROUP = "alk_world_log"
# The login a source's migrations and seed run as: owns only what they make, never a superuser.
MIGRATOR_ROLE = "alk_migrator"
# World N's reader: the login its attached MCP servers read the tables the release lists with (`mcp_servers`), in the
# reader group and nothing else.
READER_ROLE_PREFIX = "alk_r"
# Harness-owned marker role recording migrator-created NOLOGIN roles across builds on the same cluster, so
# `alk_migrator` keeps no ADMIN OPTION on them after the seed.
DECLARED_ROLES_MARKER = "alk_declared_roles"
# The harness's own relations, by name, in SQL over `pg_class c`: its `_alk_*` tables and the seed's marker.
HARNESS_RELNAME = "(c.relname LIKE '\\_alk\\_%' OR c.relname = 'harness_seed_sentinel')"
# The door's address, rendered only into the door's own processes.
WORLD_DOOR_DATABASE_URL = "WORLD_DOOR_DATABASE_URL"
# The world's own role, given to the door's processes too: the rows of the world (an actor's record change, an MCP
# tool's statement) are written with it, so a customer trigger fired by them runs with no right on the harness's
# tables. The door's role writes only the harness's tables.
WORLD_RECORDS_DATABASE_URL = "WORLD_RECORDS_DATABASE_URL"
# The reader's address, given to the tool server of a release whose attached servers read the world's tables.
WORLD_READER_DATABASE_URL = "WORLD_READER_DATABASE_URL"
# Split connection parts derived from the world's own role address (`WORLD_DATABASE_URL`), never the door's or reader's.
WORLD_DATABASE_PARTS: tuple[str, str, str, str, str] = (
    "WORLD_DATABASE_HOST",
    "WORLD_DATABASE_PORT",
    "WORLD_DATABASE_NAME",
    "WORLD_DATABASE_USER",
    "WORLD_DATABASE_PASSWORD",
)
# Standard split-setting families for PostgreSQL, in the exact order of `WORLD_DATABASE_PARTS`.
SPLIT_DATABASE_SETTINGS: tuple[tuple[str, str, str, str, str], ...] = (
    ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"),
    ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD"),
    ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"),
)
SPLIT_DATABASE_NAMES: frozenset[str] = frozenset(
    name for family in SPLIT_DATABASE_SETTINGS for name in family
)
# Switches the kit sets on an agent's process itself, never a database address.
KIT_SWITCHES: frozenset[str] = frozenset({"OPENAI_AGENTS_DISABLE_TRACING", "READ_ACTIONS"})


def database_variable_kept(name: str, kept: Iterable[str] = ()) -> bool:
    """Whether the name is kept for another use, so it is never set to a database's address."""
    return (
        controller_name_reserved(name)
        or name in CONTROLLER_CONNECTION_NAMES | {*kept} | KIT_SWITCHES
    )


def local_auth_names(contract: object) -> frozenset[str]:
    """The names a contract's local login owns (`LocalHttpAuth.kept_names`), empty when it has none."""

    def part(value: object, key: str) -> object:
        return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)

    auth = part(part(part(contract, "runtime"), "interface"), "local_auth")
    if isinstance(auth, Mapping):
        try:
            auth = LocalHttpAuth.model_validate(auth)
        except ValueError:
            return frozenset()
    return auth.kept_names if isinstance(auth, LocalHttpAuth) else frozenset()


def configuration_variable(data_store: object, kept: Iterable[str] = ()) -> str | None:
    """The variable a store's structured `configuration` names: None when it names none, so the
    reader's own rule for `configured_by` applies, and "" when the name is a split-family member
    or kept for another use (`kept`: the contract's `local_auth_names`), which no reader sets."""
    name = configured_variable(data_store)
    if not name:
        return None
    return "" if name in SPLIT_DATABASE_NAMES or database_variable_kept(name, kept) else name

# The harness's tables in a world database, and what the door may do on each. The agent's own tools have no right on
# any of them: they hold the call log grading reads, who may do what, and this trial's faults.
DOOR_TABLE_RIGHTS = {
    "_alk_tool_trace": "SELECT, INSERT",
    "_alk_action_keys": "SELECT, INSERT, UPDATE, DELETE",
    "_alk_actors": "SELECT",
    # A worker stop locks this trial's row, which takes UPDATE.
    "_alk_trial_faults": "SELECT, UPDATE",
    # A stop or a run replaces a row an earlier trial left.
    "_alk_worker_stops": "SELECT, INSERT, UPDATE",
    "_alk_worker_runs": "SELECT, INSERT, UPDATE",
}
# The harness's own marker table, which no world role may touch.
HARNESS_ONLY_TABLES = ("harness_seed_sentinel",)


def world_role_name(world_index: int) -> str:
    """World N's own login role."""
    return f"{WORLD_ROLE_PREFIX}{world_index}"


def log_role_name(world_index: int) -> str:
    """World N's log reader (`LOG_ROLE_PREFIX`)."""
    return f"{LOG_ROLE_PREFIX}{world_index}"


def store_role_name(world_index: int) -> str:
    """World N's store role (`STORE_ROLE_PREFIX`)."""
    return f"{STORE_ROLE_PREFIX}{world_index}"


def door_role_name(world_index: int) -> str:
    """World N's door's own login role."""
    return f"{DOOR_ROLE_PREFIX}{world_index}"


def reader_role_name(world_index: int) -> str:
    """World N's reader (`READER_ROLE_PREFIX`)."""
    return f"{READER_ROLE_PREFIX}{world_index}"


def has_world_reader(manifest: EnvironmentBundleV2) -> bool:
    """Whether a process of this bundle takes the reader's address."""
    token = f"{{{{{WORLD_READER_DATABASE_URL}}}}}"
    return any(
        token in value
        for process in manifest.processes
        if isinstance(process, SourceProcess)
        for value in process.environment.values()
    )


def has_world_door(manifest: EnvironmentBundleV2) -> bool:
    """Whether this bundle runs its world's door as `svc-door`; a bundle sealed before it keeps one role per world."""
    return any(process.user is ProcessUser.SVC_DOOR for process in manifest.processes)


class SeedEscalationQueries(NamedTuple):
    """The read-only queries that find a way to more rights than a world's role has. Each row is (what was found, its
    fingerprint): the fingerprint changes when the object does, so a seed that changes an object the source's own
    migrations made is caught as well as one that adds one."""

    # Our roles, made after the seed: anything one of them already has is planted, whoever planted it.
    our_roles: str
    # Any other role that is a superuser or can make roles, cluster-wide.
    other_roles: str
    # In a database: code that runs as its owner whoever calls it, or on any DDL.
    code: str
    # In a database: a harness table (`_alk_*`) that would run anything but the system's own code when the harness or
    # the door writes it, whoever made it.
    harness_tables: str = ""


# A harness table's rows are written by the superuser and the door: the table may run no code of anyone's. Any
# trigger, rule, row policy, partition or parent, any grant, or anything the table, its defaults, constraints or
# indexes use that the system did not make (a function, type, domain, operator, collation or operator class with an
# oid past the system's own, wherever it lives, `pg_catalog` included) refuses the build.
_HARNESS_FROM = "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
_HARNESS_WHERE = (
    f"WHERE {HARNESS_RELNAME} AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname NOT LIKE 'pg\\_%'"
)
_FIRST_USER_OID = 16384
# A function, operator, type or relation in `pg_catalog` the system did not make: a session on the system's own search
# path finds it first. Extension members included: an extension the restricted login may add installs into its own
# schema, so one in `pg_catalog` was put there (`ALTER EXTENSION ... ADD`) rather than installed. Written with exact
# oid comparisons only, so reading it calls nothing such an object could stand in for; run before anything else after
# the seed.
PG_CATALOG_PLANTS = (
    "SELECT 'function in pg_catalog the system did not make: ' || p.proname::text, p.oid::text FROM pg_proc p "
    f"WHERE p.pronamespace = 11::oid AND p.oid >= {_FIRST_USER_OID}::oid "
    "UNION ALL SELECT 'operator in pg_catalog the system did not make: ' || o.oprname::text, o.oid::text "
    f"FROM pg_operator o WHERE o.oprnamespace = 11::oid AND o.oid >= {_FIRST_USER_OID}::oid "
    "UNION ALL SELECT 'type in pg_catalog the system did not make: ' || t.typname::text, t.oid::text FROM pg_type t "
    f"WHERE t.typnamespace = 11::oid AND t.oid >= {_FIRST_USER_OID}::oid "
    "UNION ALL SELECT 'relation in pg_catalog the system did not make: ' || c.relname::text, c.oid::text "
    f"FROM pg_class c WHERE c.relnamespace = 11::oid AND c.oid >= {_FIRST_USER_OID}::oid"
)
HARNESS_TABLES_WITH_CODE = (
    "SELECT 'harness table ' || c.oid::regclass::text || ' is not a plain table', c.relkind::text "
    f"{_HARNESS_FROM}{_HARNESS_WHERE} AND (c.relkind NOT IN ('r', 'S', 'i') OR c.relispartition "
    "OR EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhrelid = c.oid OR i.inhparent = c.oid)) "
    "UNION ALL SELECT 'harness table ' || c.oid::regclass::text "
    "|| ' carries a trigger, rule, row policy, grant or extended statistics', "
    "md5(coalesce(c.relacl::text, '') || c.relrowsecurity::text || c.relhasrules::text) "
    f"{_HARNESS_FROM}{_HARNESS_WHERE} AND c.relkind = 'r' AND (c.relacl IS NOT NULL OR c.relrowsecurity OR c.relhasrules "
    "OR EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = c.oid AND NOT t.tgisinternal) "
    "OR EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid) "
    # `ANALYZE` evaluates a statistics object's expressions as whoever runs it.
    "OR EXISTS (SELECT 1 FROM pg_statistic_ext x WHERE x.stxrelid = c.oid)) "
    "UNION ALL SELECT DISTINCT 'harness table ' || c.oid::regclass::text || ' uses code the system did not make: ' "
    "|| pg_describe_object(d.refclassid, d.refobjid, 0), d.refobjid::text "
    f"{_HARNESS_FROM}JOIN pg_depend d ON ("
    "(d.classid = 'pg_class'::regclass AND (d.objid = c.oid "
    "OR d.objid IN (SELECT x.indexrelid FROM pg_index x WHERE x.indrelid = c.oid))) "
    "OR (d.classid = 'pg_attrdef'::regclass AND d.objid IN (SELECT a.oid FROM pg_attrdef a WHERE a.adrelid = c.oid)) "
    "OR (d.classid = 'pg_constraint'::regclass "
    "AND d.objid IN (SELECT k.oid FROM pg_constraint k WHERE k.conrelid = c.oid))) "
    "AND d.refclassid IN ('pg_proc'::regclass, 'pg_type'::regclass, 'pg_operator'::regclass, "
    "'pg_collation'::regclass, 'pg_opclass'::regclass, 'pg_opfamily'::regclass) "
    f"{_HARNESS_WHERE} AND c.relkind = 'r' AND d.refobjid >= {_FIRST_USER_OID}"
)


_HARNESS_NUMBERED_ROLE_RE = re.compile(
    rf"^({WORLD_ROLE_PREFIX}|{DOOR_ROLE_PREFIX}|{STORE_ROLE_PREFIX}"
    rf"|{LOG_ROLE_PREFIX}|{READER_ROLE_PREFIX})[0-9]+$"
)


def is_harness_role(
    name: str, world_group: str = WORLD_ROLE_GROUP, *, include_migrator: bool = False
) -> bool:
    """Whether ``name`` is one of the harness's own PostgreSQL roles."""
    fixed = (
        world_group,
        DOOR_ROLE_GROUP,
        LOG_ROLE_GROUP,
        READER_ROLE,
        DECLARED_ROLES_MARKER,
    )
    if name in fixed or (include_migrator and name == MIGRATOR_ROLE):
        return True
    return bool(_HARNESS_NUMBERED_ROLE_RE.match(name))


def harness_role_sql(
    alias: str = "r",
    world_group: str = WORLD_ROLE_GROUP,
    *,
    include_migrator: bool = False,
) -> str:
    """SQL predicate matching harness roles on ``<alias>.rolname``."""
    fixed = [
        world_group,
        DOOR_ROLE_GROUP,
        LOG_ROLE_GROUP,
        READER_ROLE,
        DECLARED_ROLES_MARKER,
    ]
    if include_migrator:
        fixed.append(MIGRATOR_ROLE)
    fixed_sql = ", ".join(f"'{role}'" for role in fixed)
    return (
        f"({alias}.rolname IN ({fixed_sql}) "
        f"OR {alias}.rolname ~ '^({WORLD_ROLE_PREFIX}|{DOOR_ROLE_PREFIX}|{STORE_ROLE_PREFIX}"
        f"|{LOG_ROLE_PREFIX}|{READER_ROLE_PREFIX})[0-9]+$')"
    )


def seed_escalation_queries(world_group: str) -> SeedEscalationQueries:
    """The queries for a world group ``world_group``, the group every world's role is a member of."""
    our_role = harness_role_sql("r", world_group)
    our_roles = (
        "SELECT 'role ' || r.rolname || ' has an attribute the harness never gives it', '' "
        f"FROM pg_roles r WHERE ({our_role} OR r.rolname = '{MIGRATOR_ROLE}') "
        "AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication "
        f"OR (r.rolbypassrls AND r.rolname !~ '^{STORE_ROLE_PREFIX}[0-9]+$')) "
        "UNION ALL SELECT 'role ' || r.rolname || ' is a member of ' || g.rolname, '' "
        "FROM pg_auth_members a JOIN pg_roles r ON r.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
        "JOIN pg_roles gr ON gr.oid = a.grantor "
        f"WHERE {our_role} AND NOT ("
        "gr.rolname = current_user AND ("
        f"(g.rolname = '{world_group}' AND (r.rolname ~ '^({WORLD_ROLE_PREFIX}|{STORE_ROLE_PREFIX})[0-9]+$' "
        f"OR r.rolname = '{DOOR_ROLE_GROUP}')) "
        f"OR (g.rolname = '{READER_ROLE}' AND (r.rolname ~ '^{READER_ROLE_PREFIX}[0-9]+$' "
        f"OR r.rolname = '{world_group}')) "
        f"OR (g.rolname = '{LOG_ROLE_GROUP}' AND r.rolname ~ '^{LOG_ROLE_PREFIX}[0-9]+$') "
        f"OR (g.rolname = '{DOOR_ROLE_GROUP}' AND r.rolname ~ '^{DOOR_ROLE_PREFIX}[0-9]+$') "
        f"OR (r.rolname = '{DECLARED_ROLES_MARKER}' AND g.rolname NOT LIKE 'pg\\_%' AND NOT a.admin_option) "
        f"OR (r.rolname ~ '^{WORLD_ROLE_PREFIX}[0-9]+$' AND EXISTS ("
        "SELECT 1 FROM pg_auth_members am "
        "JOIN pg_roles mg ON mg.oid = am.member "
        "JOIN pg_roles mgr ON mgr.oid = am.grantor "
        f"WHERE am.roleid = g.oid AND mgr.rolname = current_user "
        f"AND (mg.rolname = '{DECLARED_ROLES_MARKER}' "
        f"OR (mg.rolname = '{MIGRATOR_ROLE}' AND am.admin_option))))))"
    )
    other_roles = (
        "SELECT 'role ' || rolname || ' is a superuser or can create roles', "
        "rolsuper::text || rolcreaterole::text FROM pg_roles "
        "WHERE (rolsuper OR rolcreaterole) AND rolname <> current_user"
    )
    # A SECURITY DEFINER function runs as its owner: it is a way to more rights only when that owner is a superuser or
    # holds a right on a harness table. One the migrations' login owns (no superuser, no harness right) runs as that.
    owner_reaches = (
        "(o.rolsuper OR EXISTS (SELECT 1 FROM pg_class c WHERE c.relkind IN ('r', 'p', 'v', 'm') "
        "AND c.relname LIKE '\\_alk\\_%' AND has_table_privilege(o.oid, c.oid, 'SELECT, INSERT, UPDATE, DELETE')))"
    )
    code = (
        "SELECT 'event trigger ' || evtname, "
        "md5(evtevent || evtfoid::text || evtenabled::text || evtowner::text || coalesce(evttags::text, '')) "
        "FROM pg_event_trigger "
        "UNION ALL SELECT CASE WHEN p.prosecdef THEN 'security definer function ' "
        "ELSE 'function in untrusted language ' || l.lanname || ' ' END || p.oid::regprocedure::text, "
        "md5(p.prosrc || coalesce(p.probin, '') || p.proowner::text || coalesce(p.proconfig::text, '') "
        "|| coalesce(p.proacl::text, '')) "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang "
        "JOIN pg_roles o ON o.oid = p.proowner "
        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
        f"AND ((p.prosecdef AND {owner_reaches}) OR (NOT l.lanpltrusted AND l.lanname NOT IN ('internal', 'c')))"
        # A trigger or rule set to fire even with triggers suspended (ENABLE ALWAYS / REPLICA): a reset, whoever runs
        # it, would run the world's code. Refused at the build, not first met at a reset.
        " UNION ALL SELECT 'trigger ' || t.tgname::text || ' on ' || t.tgrelid::regclass::text || ' is set to fire even "
        "with triggers suspended (ENABLE ALWAYS or REPLICA)', t.oid::text FROM pg_trigger t "
        "WHERE NOT t.tgisinternal AND t.tgenabled IN ('A', 'R')"
        " UNION ALL SELECT 'rule ' || r.rulename::text || ' on ' || r.ev_class::regclass::text || ' is set to fire even "
        "with triggers suspended (ENABLE ALWAYS or REPLICA)', r.oid::text FROM pg_rewrite r "
        "WHERE r.ev_enabled IN ('A', 'R')"
        # A harness table someone else made, or one with a trigger or rule: the harness adopts a table it finds
        # (CREATE TABLE IF NOT EXISTS), and a superuser or the door writing it would run that code.
        " UNION ALL SELECT 'harness table ' || c.oid::regclass::text || ' made by another role or carrying a trigger "
        "or rule', md5(c.relowner::text || coalesce(c.relacl::text, '') || c.relhastriggers::text "
        "|| c.relhasrules::text) "
        "FROM pg_class c JOIN pg_roles o ON o.oid = c.relowner "
        "WHERE c.relname LIKE '\\_alk\\_%' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        "AND (NOT o.rolsuper OR c.relhastriggers OR c.relhasrules OR EXISTS "
        "(SELECT 1 FROM pg_trigger t WHERE t.tgrelid = c.oid AND NOT t.tgisinternal))"
    )
    return SeedEscalationQueries(our_roles, other_roles, code, HARNESS_TABLES_WITH_CODE)


def seed_escalation_reason(process_name: str, found: Iterable[str], made_by: str = "seed") -> str:
    """Why the build is refused, and what to change in the seed or the migrations (``made_by``)."""
    return (
        f"{process_name}: the {made_by} gave rights no world may have: "
        + "; ".join(sorted(set(found)))
        + f". Change the {made_by} so it gives no role SUPERUSER, CREATEROLE, CREATEDB, REPLICATION or BYPASSRLS, puts "
        "no role in another, leaves the harness's roles and _alk_ tables as they are (no trigger, rule or own copy of "
        "one), and defines no event trigger, function in an untrusted language, or SECURITY DEFINER function owned by a "
        "superuser."
    )
