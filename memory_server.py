#!/usr/bin/env python3
"""
Memory MCP Server — persistent cross-session knowledge base.
Stores project context, commands, decisions, codebase map, WIP, preferences,
conventions, session history, and knowledge pieces with full-text search.
"""

import json, sys, os, sqlite3, datetime, uuid, re

DB_PATH = os.environ.get(
    "MEMORY_DB_PATH",
    os.path.expanduser("~/.opencode/memory_store.db"),
)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS kv_store (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            namespace TEXT DEFAULT 'default',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_kv_ns ON kv_store(namespace);

        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            root_path TEXT,
            language TEXT,
            framework TEXT,
            build_tool TEXT,
            test_framework TEXT,
            lint_tool TEXT,
            typecheck_tool TEXT,
            dev_command TEXT,
            description TEXT,
            metadata JSON DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            command TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'dev',
            workdir TEXT,
            project TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cmd_cat ON commands(category);

        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            rationale TEXT,
            alternatives TEXT,
            category TEXT DEFAULT 'architecture',
            tags TEXT DEFAULT '[]',
            project TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            path TEXT,
            description TEXT,
            purpose TEXT,
            metadata JSON DEFAULT '{}',
            project TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ent_type ON entities(type);
        CREATE INDEX IF NOT EXISTS idx_ent_project ON entities(project);

        CREATE TABLE IF NOT EXISTS entity_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            target_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            rel_type TEXT NOT NULL,
            metadata JSON DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rel_src ON entity_relations(source_id);
        CREATE INDEX IF NOT EXISTS idx_rel_tgt ON entity_relations(target_id);

        CREATE TABLE IF NOT EXISTS preferences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            value JSON NOT NULL,
            category TEXT DEFAULT 'general',
            description TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conventions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            pattern TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT DEFAULT 'code_style',
            example TEXT,
            project TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS wip (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task TEXT NOT NULL,
            status TEXT DEFAULT 'in_progress',
            priority TEXT DEFAULT 'medium',
            description TEXT,
            files TEXT DEFAULT '[]',
            notes TEXT,
            project TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wip_status ON wip(status);

        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT UNIQUE NOT NULL,
            summary TEXT,
            key_decisions TEXT DEFAULT '[]',
            open_questions TEXT DEFAULT '[]',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            category TEXT DEFAULT 'general',
            tags TEXT DEFAULT '[]',
            source TEXT,
            project TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            title, content, tags, content=knowledge, content_rowid=id
        );
    """)
    conn.commit()
    return conn


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def r_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def r_error(rid, code, msg):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def json_dumps(obj):
    return json.dumps(obj, indent=2, default=str)


TOOLS = [
    {
        "name": "memory_set",
        "description": "Store a value by key in a namespace. Use for any general-purpose persistence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Unique key for the value"},
                "value": {"type": "string", "description": "Value to store"},
                "namespace": {"type": "string", "description": "Namespace (default: 'default')"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "memory_get",
        "description": "Retrieve a stored value by key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Key to look up"},
                "namespace": {"type": "string", "description": "Namespace (default: 'default')"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "memory_search",
        "description": "Full-text search across all stored knowledge (keys, values, titles, content, tags).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term"},
                "namespace": {"type": "string", "description": "Optional namespace filter"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete a stored value by key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Key to delete"},
                "namespace": {"type": "string", "description": "Namespace (default: 'default')"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "memory_list",
        "description": "List all keys in a namespace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string", "description": "Namespace (default: 'default')"},
                "limit": {"type": "number", "description": "Max results (default: 100)"},
            },
        },
    },
    {
        "name": "memory_namespaces",
        "description": "List all namespaces used in storage.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "project_set",
        "description": "Register or update a project with full metadata (language, framework, build tools, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Project name"},
                "root_path": {"type": "string", "description": "Absolute path to project root"},
                "language": {"type": "string", "description": "Primary programming language"},
                "framework": {"type": "string", "description": "Framework(s) used"},
                "build_tool": {"type": "string", "description": "Build tool (npm, cargo, make, etc.)"},
                "test_framework": {"type": "string", "description": "Test framework (jest, pytest, etc.)"},
                "lint_tool": {"type": "string", "description": "Linter (eslint, ruff, etc.)"},
                "typecheck_tool": {"type": "string", "description": "Typechecker (tsc, mypy, etc.)"},
                "dev_command": {"type": "string", "description": "Command to start dev server"},
                "description": {"type": "string", "description": "Brief project description"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "project_get",
        "description": "Retrieve project metadata by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Project name"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "project_list",
        "description": "List all registered projects.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "command_set",
        "description": "Register a command (build, test, lint, typecheck, dev, deploy).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short name for the command (e.g. 'test', 'lint')"},
                "command": {"type": "string", "description": "The shell command to run"},
                "description": {"type": "string", "description": "What this command does"},
                "category": {"type": "string", "description": "Category: build, test, lint, typecheck, dev, deploy"},
                "workdir": {"type": "string", "description": "Working directory for the command"},
                "project": {"type": "string", "description": "Associated project name"},
            },
            "required": ["name", "command", "description"],
        },
    },
    {
        "name": "command_get",
        "description": "Retrieve a registered command by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Command name"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "command_list",
        "description": "List all registered commands, optionally filtered by category.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Filter by category (build/test/lint/typecheck/dev/deploy)"},
            },
        },
    },
    {
        "name": "decision_add",
        "description": "Log an architecture or design decision with rationale.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Decision title"},
                "description": {"type": "string", "description": "What was decided"},
                "rationale": {"type": "string", "description": "Why this decision was made"},
                "alternatives": {"type": "string", "description": "Alternatives considered"},
                "category": {"type": "string", "description": "Category (architecture, design, process, etc.)"},
                "tags": {"type": "string", "description": "Comma-separated tags"},
            },
            "required": ["title", "description"],
        },
    },
    {
        "name": "decision_list",
        "description": "List logged decisions, optionally filtered by category or tag.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Filter by category"},
                "tag": {"type": "string", "description": "Filter by tag"},
                "limit": {"type": "number", "description": "Max results (default: 50)"},
            },
        },
    },
    {
        "name": "entity_set",
        "description": "Register a codebase entity (file, directory, class, component, route, API, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Entity name"},
                "type": {"type": "string", "description": "Type: file, directory, class, function, component, route, api, database, table, etc."},
                "path": {"type": "string", "description": "File path or URL"},
                "description": {"type": "string", "description": "What this entity is"},
                "purpose": {"type": "string", "description": "Its purpose in the codebase"},
                "project": {"type": "string", "description": "Associated project"},
            },
            "required": ["name", "type"],
        },
    },
    {
        "name": "entity_relation_add",
        "description": "Record a relationship between two entities (imports, depends-on, contains, calls, extends).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_name": {"type": "string", "description": "Source entity name"},
                "target_name": {"type": "string", "description": "Target entity name"},
                "rel_type": {"type": "string", "description": "Relationship type (imports, depends_on, contains, calls, extends, implements, uses)"},
            },
            "required": ["source_name", "target_name", "rel_type"],
        },
    },
    {
        "name": "entity_search",
        "description": "Search codebase entities by name, type, or description.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term"},
                "type": {"type": "string", "description": "Filter by entity type"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "preference_set",
        "description": "Set a user or project preference (naming conventions, style rules, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Preference key (e.g. 'naming.camelCase', 'style.quotes')"},
                "value": {"type": "string", "description": "Preference value (JSON-encodable)"},
                "category": {"type": "string", "description": "Category (code_style, naming, communication, workflow, etc.)"},
                "description": {"type": "string", "description": "What this preference controls"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "preference_get",
        "description": "Retrieve a preference by key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Preference key"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "preference_list",
        "description": "List all preferences, optionally filtered by category.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Filter by category"},
            },
        },
    },
    {
        "name": "convention_add",
        "description": "Record a coding convention or pattern used in the project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Convention name (e.g. 'Error handling pattern')"},
                "pattern": {"type": "string", "description": "The pattern or rule"},
                "description": {"type": "string", "description": "Explanation of the convention"},
                "category": {"type": "string", "description": "Category (code_style, naming, error_handling, testing, architecture)"},
                "example": {"type": "string", "description": "Code example"},
            },
            "required": ["name", "pattern", "description"],
        },
    },
    {
        "name": "convention_list",
        "description": "List coding conventions, optionally filtered by category.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Filter by category"},
            },
        },
    },
    {
        "name": "wip_add",
        "description": "Track a work-in-progress task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Task description"},
                "status": {"type": "string", "description": "Status: in_progress, blocked, completed, cancelled"},
                "priority": {"type": "string", "description": "Priority: high, medium, low"},
                "description": {"type": "string", "description": "Detailed description"},
                "files": {"type": "string", "description": "Comma-separated file paths involved"},
                "notes": {"type": "string", "description": "Additional notes"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "wip_update",
        "description": "Update WIP task status or notes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "number", "description": "WIP task ID"},
                "status": {"type": "string", "description": "New status"},
                "notes": {"type": "string", "description": "Additional notes to append"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "wip_list",
        "description": "List WIP tasks, optionally filtered by status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter by status"},
                "limit": {"type": "number", "description": "Max results (default: 20)"},
            },
        },
    },
    {
        "name": "knowledge_add",
        "description": "Store a piece of knowledge (learned behavior, gotcha, trick, reference). Supports full-text search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Unique identifier (e.g. 'python.gotcha.mutable-defaults')"},
                "title": {"type": "string", "description": "Title of the knowledge piece"},
                "content": {"type": "string", "description": "The knowledge content"},
                "category": {"type": "string", "description": "Category (gotcha, trick, pattern, reference, config, api)"},
                "tags": {"type": "string", "description": "Comma-separated tags"},
                "source": {"type": "string", "description": "Source reference (URL, file, etc.)"},
            },
            "required": ["key", "title", "content"],
        },
    },
    {
        "name": "knowledge_search",
        "description": "Full-text search across all knowledge pieces.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "category": {"type": "string", "description": "Filter by category"},
                "limit": {"type": "number", "description": "Max results (default: 20)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "session_start",
        "description": "Start a new session to track context. Call this at the beginning of each session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Brief session summary"},
            },
        },
    },
    {
        "name": "session_save",
        "description": "Update the current session with key decisions and open questions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_decisions": {"type": "string", "description": "Key decisions made this session"},
                "open_questions": {"type": "string", "description": "Open questions remaining"},
            },
        },
    },
    {
        "name": "memory_stats",
        "description": "Get statistics about stored memory (counts by category).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_clear_namespace",
        "description": "Delete all entries in a namespace. Use with caution.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string", "description": "Namespace to clear"},
            },
            "required": ["namespace"],
        },
    },
]


def handle(req):
    rid, method = req.get("id"), req.get("method")

    if method == "tools/list":
        return r_result(rid, {"tools": TOOLS})

    if method == "tools/call":
        name = req["params"]["name"]
        args = req["params"].get("arguments", {})
        try:
            db = get_db()
            t = now()

            # --- KV Store ---
            if name == "memory_set":
                key, value = args["key"], args["value"]
                ns = args.get("namespace", "default")
                db.execute(
                    """INSERT INTO kv_store (key, value, namespace, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (f"{ns}:{key}" if ns != "default" else key, value, ns, t, t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Stored {ns}:{key}"}]})

            if name == "memory_get":
                key = args["key"]
                ns = args.get("namespace", "default")
                row = db.execute(
                    "SELECT value FROM kv_store WHERE key=? AND namespace=?",
                    (f"{ns}:{key}" if ns != "default" else key, ns),
                ).fetchone()
                if row:
                    return r_result(rid, {"content": [{"type": "text", "text": row["value"]}]})
                return r_result(rid, {"content": [{"type": "text", "text": "null"}]})

            if name == "memory_search":
                q = f"%{args['query']}%"
                ns = args.get("namespace")
                rows = db.execute(
                    """SELECT key, value, namespace FROM kv_store
                       WHERE key LIKE ? OR value LIKE ?
                       ORDER BY updated_at DESC LIMIT 50""",
                    (q, q),
                ).fetchall()
                results = [dict(r) for r in rows]
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps(results)}]})

            if name == "memory_delete":
                key = args["key"]
                ns = args.get("namespace", "default")
                db.execute(
                    "DELETE FROM kv_store WHERE key=? AND namespace=?",
                    (f"{ns}:{key}" if ns != "default" else key, ns),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": "Deleted"}]})

            if name == "memory_list":
                ns = args.get("namespace", "default")
                limit = args.get("limit", 100)
                rows = db.execute(
                    "SELECT key, created_at, updated_at FROM kv_store WHERE namespace=? LIMIT ?",
                    (ns, limit),
                ).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            if name == "memory_namespaces":
                rows = db.execute("SELECT DISTINCT namespace FROM kv_store").fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([r["namespace"] for r in rows])}]})

            if name == "memory_clear_namespace":
                ns = args["namespace"]
                db.execute("DELETE FROM kv_store WHERE namespace=?", (ns,))
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Cleared namespace {ns}"}]})

            # --- Projects ---
            if name == "project_set":
                pname = args["name"]
                existing = db.execute("SELECT id FROM projects WHERE name=?", (pname,)).fetchone()
                if existing:
                    db.execute(
                        """UPDATE projects SET root_path=?, language=?, framework=?, build_tool=?,
                           test_framework=?, lint_tool=?, typecheck_tool=?, dev_command=?,
                           description=?, updated_at=? WHERE name=?""",
                        (
                            args.get("root_path"), args.get("language"), args.get("framework"),
                            args.get("build_tool"), args.get("test_framework"), args.get("lint_tool"),
                            args.get("typecheck_tool"), args.get("dev_command"),
                            args.get("description"), t, pname,
                        ),
                    )
                else:
                    db.execute(
                        """INSERT INTO projects (name, root_path, language, framework, build_tool,
                           test_framework, lint_tool, typecheck_tool, dev_command, description, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            pname, args.get("root_path"), args.get("language"), args.get("framework"),
                            args.get("build_tool"), args.get("test_framework"), args.get("lint_tool"),
                            args.get("typecheck_tool"), args.get("dev_command"),
                            args.get("description"), t, t,
                        ),
                    )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Project '{pname}' saved"}]})

            if name == "project_get":
                row = db.execute("SELECT * FROM projects WHERE name=?", (args["name"],)).fetchone()
                if row:
                    return r_result(rid, {"content": [{"type": "text", "text": json_dumps(dict(row))}]})
                return r_result(rid, {"content": [{"type": "text", "text": "null"}]})

            if name == "project_list":
                rows = db.execute(
                    "SELECT name, language, framework, root_path FROM projects ORDER BY updated_at DESC"
                ).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Commands ---
            if name == "command_set":
                cname = args["name"]
                db.execute(
                    """INSERT INTO commands (name, command, description, category, workdir, project, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(name) DO UPDATE SET
                           command=excluded.command, description=excluded.description,
                           category=excluded.category, workdir=excluded.workdir,
                           project=excluded.project, updated_at=excluded.updated_at""",
                    (cname, args["command"], args["description"], args.get("category", "dev"),
                     args.get("workdir"), args.get("project"), t, t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Command '{cname}' saved"}]})

            if name == "command_get":
                row = db.execute("SELECT * FROM commands WHERE name=?", (args["name"],)).fetchone()
                if row:
                    return r_result(rid, {"content": [{"type": "text", "text": json_dumps(dict(row))}]})
                return r_result(rid, {"content": [{"type": "text", "text": "null"}]})

            if name == "command_list":
                cat = args.get("category")
                if cat:
                    rows = db.execute(
                        "SELECT name, command, description, category FROM commands WHERE category=? ORDER BY name",
                        (cat,),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT name, command, description, category FROM commands ORDER BY category, name"
                    ).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Decisions ---
            if name == "decision_add":
                tags_str = args.get("tags", "")
                tags_list = [t.strip() for t in tags_str.split(",") if t.strip()]
                db.execute(
                    """INSERT INTO decisions (title, description, rationale, alternatives, category, tags, project, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (args["title"], args["description"], args.get("rationale"), args.get("alternatives"),
                     args.get("category", "architecture"), json_dumps(tags_list),
                     args.get("project"), t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Decision '{args['title']}' logged"}]})

            if name == "decision_list":
                limit = args.get("limit", 50)
                q = "SELECT * FROM decisions"
                params = []
                filters = []
                if args.get("category"):
                    filters.append("category=?")
                    params.append(args["category"])
                if args.get("tag"):
                    filters.append("tags LIKE ?")
                    params.append(f'%"${args["tag"]}"%')
                if filters:
                    q += " WHERE " + " AND ".join(filters)
                q += " ORDER BY created_at DESC LIMIT ?"
                params.append(limit)
                rows = db.execute(q, params).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Entities ---
            if name == "entity_set":
                ename = args["name"]
                etype = args["type"]
                db.execute(
                    """INSERT INTO entities (name, type, path, description, purpose, project, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(name) DO UPDATE SET
                           type=excluded.type, path=excluded.path, description=excluded.description,
                           purpose=excluded.purpose, project=excluded.project, updated_at=excluded.updated_at""",
                    (ename, etype, args.get("path"), args.get("description"),
                     args.get("purpose"), args.get("project"), t, t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Entity '{ename}' saved"}]})

            if name == "entity_relation_add":
                src = db.execute("SELECT id FROM entities WHERE name=?", (args["source_name"],)).fetchone()
                tgt = db.execute("SELECT id FROM entities WHERE name=?", (args["target_name"],)).fetchone()
                if not src or not tgt:
                    return r_error(rid, -32000, "Source or target entity not found. Register them first via entity_set.")
                db.execute(
                    """INSERT INTO entity_relations (source_id, target_id, rel_type, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (src["id"], tgt["id"], args["rel_type"], t),
                )
                db.commit()
                return r_result(rid, {
                    "content": [{"type": "text", "text": f"Relation '{args['rel_type']}' from '{args['source_name']}' → '{args['target_name']}' saved"}]
                })

            if name == "entity_search":
                q = f"%{args['query']}%"
                q2 = args.get("type")
                if q2:
                    rows = db.execute(
                        "SELECT * FROM entities WHERE (name LIKE ? OR description LIKE ? OR purpose LIKE ?) AND type=?",
                        (q, q, q, q2),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT * FROM entities WHERE name LIKE ? OR description LIKE ? OR purpose LIKE ?",
                        (q, q, q),
                    ).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Preferences ---
            if name == "preference_set":
                db.execute(
                    """INSERT INTO preferences (key, value, category, description, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET
                           value=excluded.value, category=excluded.category,
                           description=excluded.description, updated_at=excluded.updated_at""",
                    (args["key"], args["value"], args.get("category", "general"),
                     args.get("description"), t, t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Preference '{args['key']}' saved"}]})

            if name == "preference_get":
                row = db.execute("SELECT * FROM preferences WHERE key=?", (args["key"],)).fetchone()
                if row:
                    return r_result(rid, {"content": [{"type": "text", "text": json_dumps(dict(row))}]})
                return r_result(rid, {"content": [{"type": "text", "text": "null"}]})

            if name == "preference_list":
                cat = args.get("category")
                if cat:
                    rows = db.execute("SELECT * FROM preferences WHERE category=? ORDER BY key", (cat,)).fetchall()
                else:
                    rows = db.execute("SELECT * FROM preferences ORDER BY category, key").fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Conventions ---
            if name == "convention_add":
                db.execute(
                    """INSERT INTO conventions (name, pattern, description, category, example, project, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (args["name"], args["pattern"], args["description"],
                     args.get("category", "code_style"), args.get("example"),
                     args.get("project"), t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Convention '{args['name']}' saved"}]})

            if name == "convention_list":
                cat = args.get("category")
                if cat:
                    rows = db.execute(
                        "SELECT * FROM conventions WHERE category=? ORDER BY name", (cat,),
                    ).fetchall()
                else:
                    rows = db.execute("SELECT * FROM conventions ORDER BY category, name").fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- WIP ---
            if name == "wip_add":
                files_str = args.get("files", "")
                files_list = [f.strip() for f in files_str.split(",") if f.strip()]
                db.execute(
                    """INSERT INTO wip (task, status, priority, description, files, notes, project, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (args["task"], args.get("status", "in_progress"), args.get("priority", "medium"),
                     args.get("description"), json_dumps(files_list), args.get("notes"),
                     args.get("project"), t, t),
                )
                db.commit()
                return r_result(rid, {
                    "content": [{"type": "text", "text": f"WIP task '{args['task']}' created"}]
                })

            if name == "wip_update":
                tid = args["task_id"]
                updates = []
                params = []
                if args.get("status"):
                    updates.append("status=?")
                    params.append(args["status"])
                if args.get("notes"):
                    existing = db.execute("SELECT notes FROM wip WHERE id=?", (tid,)).fetchone()
                    old_notes = existing["notes"] or "" if existing else ""
                    new_notes = old_notes + "\n---\n" + args["notes"] if old_notes else args["notes"]
                    updates.append("notes=?")
                    params.append(new_notes)
                if updates:
                    updates.append("updated_at=?")
                    params.append(t)
                    params.append(tid)
                    db.execute(f"UPDATE wip SET {', '.join(updates)} WHERE id=?", params)
                    db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"WIP task {tid} updated"}]})

            if name == "wip_list":
                status_filter = args.get("status")
                limit = args.get("limit", 20)
                if status_filter:
                    rows = db.execute(
                        "SELECT * FROM wip WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                        (status_filter, limit),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT * FROM wip ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps([dict(r) for r in rows])}]})

            # --- Knowledge ---
            if name == "knowledge_add":
                tags_str = args.get("tags", "")
                tags_list = [t.strip() for t in tags_str.split(",") if t.strip()]
                db.execute(
                    """INSERT INTO knowledge (key, title, content, category, tags, source, project, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET
                           title=excluded.title, content=excluded.content, category=excluded.category,
                           tags=excluded.tags, source=excluded.source, updated_at=excluded.updated_at""",
                    (args["key"], args["title"], args["content"], args.get("category", "general"),
                     json_dumps(tags_list), args.get("source"), args.get("project"), t, t),
                )
                row_id = db.execute("SELECT id FROM knowledge WHERE key=?", (args["key"],)).fetchone()["id"]
                try:
                    db.execute(
                        "INSERT INTO knowledge_fts(rowid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (row_id, args["title"], args["content"], " ".join(tags_list)),
                    )
                except sqlite3.IntegrityError:
                    db.execute(
                        "UPDATE knowledge_fts SET title=?, content=?, tags=? WHERE rowid=?",
                        (args["title"], args["content"], " ".join(tags_list), row_id),
                    )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Knowledge '{args['key']}' saved"}]})

            if name == "knowledge_search":
                query = args["query"]
                limit = args.get("limit", 20)
                cat = args.get("category")
                try:
                    rows = db.execute(
                        """SELECT k.*, rank FROM knowledge_fts
                           JOIN knowledge k ON k.id = knowledge_fts.rowid
                           WHERE knowledge_fts MATCH ?""" + (" AND k.category=?" if cat else ""),
                        (query, cat) if cat else (query,),
                    ).fetchall()
                    if not rows:
                        rows = db.execute(
                            """SELECT k.* FROM knowledge k
                               WHERE k.title LIKE ? OR k.content LIKE ?""" + (" AND k.category=?" if cat else ""),
                            (f"%{query}%", f"%{query}%", cat) if cat else (f"%{query}%", f"%{query}%"),
                        ).fetchall()
                except sqlite3.OperationalError:
                    rows = db.execute(
                        """SELECT k.* FROM knowledge k
                           WHERE k.title LIKE ? OR k.content LIKE ?""" + (" AND k.category=?" if cat else ""),
                        (f"%{query}%", f"%{query}%", cat) if cat else (f"%{query}%", f"%{query}%"),
                    ).fetchall()
                results = [dict(r) for r in rows[:limit]]
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps(results)}]})

            # --- Sessions ---
            if name == "session_start":
                sid = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO sessions (session_id, summary, created_at) VALUES (?, ?, ?)",
                    (sid, args.get("summary", ""), t),
                )
                db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": f"Session started: {sid}"}]})

            if name == "session_save":
                row = db.execute(
                    "SELECT id FROM sessions ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if row:
                    existing = db.execute(
                        "SELECT key_decisions, open_questions FROM sessions WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    kd = json.loads(existing["key_decisions"] or "[]")
                    oq = json.loads(existing["open_questions"] or "[]")
                    if args.get("key_decisions"):
                        kd.append({"text": args["key_decisions"], "at": t})
                    if args.get("open_questions"):
                        oq.append({"text": args["open_questions"], "at": t})
                    db.execute(
                        "UPDATE sessions SET key_decisions=?, open_questions=? WHERE id=?",
                        (json_dumps(kd), json_dumps(oq), row["id"]),
                    )
                    db.commit()
                return r_result(rid, {"content": [{"type": "text", "text": "Session saved"}]})

            # --- Stats ---
            if name == "memory_stats":
                stats = {}
                for table in ["kv_store", "projects", "commands", "decisions", "entities",
                              "preferences", "conventions", "wip", "knowledge", "sessions"]:
                    row = db.execute(f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
                    stats[table] = row["cnt"]
                return r_result(rid, {"content": [{"type": "text", "text": json_dumps(stats)}]})

            return r_error(rid, -32602, f"Unknown tool: {name}")

        except Exception as e:
            return r_error(rid, -32000, f"{type(e).__name__}: {e}")

    return r_error(rid, -32601, f"Method not found: {method}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            resp = handle(json.loads(line))
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        except json.JSONDecodeError:
            pass
        except Exception:
            pass


if __name__ == "__main__":
    main()
