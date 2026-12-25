# Spirrow-Prismind

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-Compatible-green.svg)](https://modelcontextprotocol.io)

**MCP Server for Context-Aware Knowledge Management**

An MCP (Model Context Protocol) server that integrates multiple data sources—Google Drive, RAG (Retrieval-Augmented Generation), and MCP Memory Server—to provide context-aware knowledge management for AI assistants.

> **Note**: 日本語版は [README.ja.md](README.ja.md) を参照してください。

## Features

- **Session Management**: Save and restore work states, automatically suggest relevant documents
- **Project Management**: Switch between multiple projects, search for similar projects
- **Document Operations**: Google Docs integration with automatic catalog registration
- **Catalog Management**: Semantic search with Google Sheets synchronization
- **Knowledge Management**: RAG-based knowledge storage and retrieval

## Requirements

- Python 3.11 or higher
- Google Cloud project with OAuth 2.0 credentials
- RAG server (ChromaDB compatible)
- MCP Memory Server (optional)

## Installation

```bash
# Clone the repository
git clone https://github.com/SpirrowGames/spirrow-prismind.git
cd spirrow-prismind

# Install the package
pip install -e .
```

## Configuration

1. **Copy the example config:**
   ```bash
   cp config.toml.example config.toml
   ```

2. **Set up Google OAuth credentials:**
   - Create a project in [Google Cloud Console](https://console.cloud.google.com/)
   - Enable Google Docs, Drive, and Sheets APIs
   - Create OAuth 2.0 credentials (Desktop application)
   - Download `credentials.json` and place it in the config directory

3. **Configure external services in `config.toml`:**
   - RAG Server endpoint (ChromaDB compatible)
   - MCP Memory Server connection (optional)

## Usage

### With Claude Desktop

Add to your Claude Desktop configuration (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "prismind": {
      "command": "spirrow-prismind",
      "env": {
        "PRISMIND_CONFIG": "/path/to/config.toml"
      }
    }
  }
}
```

### With Claude Code

Add to your Claude Code settings:

```json
{
  "mcpServers": {
    "prismind": {
      "command": "spirrow-prismind",
      "env": {
        "PRISMIND_CONFIG": "/path/to/config.toml"
      }
    }
  }
}
```

## Available Tools

### Session Management
| Tool | Description |
|------|-------------|
| `start_session` | Start a session and restore previous state |
| `end_session` | End session and save state for handoff |
| `save_session` | Save intermediate session state |
| `list_sessions` | List all sessions for a project |
| `delete_session` | Delete a specific session |
| `list_context_authors` | List the distinct context authors/roles saved for a project |

`start_session` / `end_session` / `save_session` / `delete_session` accept an
optional `author` argument. It adds a partition segment to the session key
(`prismind:session:{project}:{user}:{author}`), so one project+user can hold
multiple independent contexts — one per author/role. An empty `author` keeps
the legacy key for backward compatibility.

`start_session` / `end_session` / `save_session` / `update_session_progress` /
`delete_session` also accept an optional `thread` argument, which partitions an
author's context per thread under a separate key namespace
(`prismind:thread_session:{project}:{user}:{author}:{thread}`). `thread`
requires `author`, and must not be whitespace only or contain `:`. With a
`thread`, the save-type tools echo the resolved `partition: {user, author,
thread}`, and `start_session` adds `thread_state`: `found` / `none` (with
`partition`; `none` returns an empty state and never falls back to the
author-level record) or `unread` (the store was not read; `reason` and
`resolved` instead of `partition`). Calls without `thread` behave as before.

With a `thread`, `author` must resolve to a registered identity of the user
(ADR-2026-05-29-11): it is matched case-insensitively with whitespace / `_` /
`-` runs treated alike (`bohr`, ` BOHR ` -> `Bohr`), or through an explicit
alias (`bohr_main` -> `Bohr`), and the key and `partition` use the canonical
name. An unknown or ambiguous author fails with `success: false`,
`error_kind: "partition_not_found"` and `candidates` (plus `collisions` when
ambiguous) before any session key is touched. The `unread` exits come first.
Calls without `thread` keep the raw author and are not resolved.

### Project Management
| Tool | Description |
|------|-------------|
| `setup_project` | Set up a new project |
| `switch_project` | Switch to another project |
| `list_projects` | List all projects |
| `update_project` | Update project settings |
| `delete_project` | Delete a project |

### Document Operations
| Tool | Description |
|------|-------------|
| `get_document` | Search and retrieve documents |
| `create_document` | Create a new document |
| `update_document` | Update an existing document |

### Catalog Operations
| Tool | Description |
|------|-------------|
| `search_catalog` | Search the document catalog |
| `sync_catalog` | Sync catalog (Sheets → RAG) |
| `check_document_links` | Read-only lint of document links: broken / dead / orphan / stale / unverified / superseded_active / invalid_link / invalid_decides / decide_citation_missing / duplicate_source_key (filesystem backend). On `type: wiki` `kind: thread` source items with `decides` only, it checks: `decides` is a list of mappings; `msg` exists and is a string; `context`, when present, is a list (element types not checked); the `sha` / `context` / `context_sha` key combination; `sha` / `context_sha` are exactly `sha256:` + 64 lowercase hex; each body `(src: sN#msg-n)` msg is in that item's `decides[].msg` or `decides[].context` (strings only). Other `decides` shapes, other `sources` checks (except that, in a `type: wiki` document, `duplicate_source_key` checks whether the string `key` of mapping items is repeated within the page; the form of `key` is not checked), §6.4 (a)/(b)/(d) and conventions v1.5 as a whole are not checked; zero findings do not guarantee §6.2.1 conformance |

### Knowledge Operations
| Tool | Description |
|------|-------------|
| `add_knowledge` | Add knowledge entries |
| `search_knowledge` | Search knowledge base |
| `update_knowledge` | Update an existing knowledge entry |
| `get_knowledge` | Read one knowledge entry by ID (not found vs. unreadable are distinct) |
| `delete_knowledge` | Delete a shared knowledge entry by ID (optional `project` / `category` safety checks). Who may call it depends on the transport; see below |

**Who may delete knowledge** (T-prismind-delete-knowledge-restoration, ruling A msg-829; its "enforce_principal off / on" is not a setting but the transport modes below, msg-898 / msg-901):

| Path | Condition | Result |
|------|-----------|--------|
| stdio (`MODE_STDIO`) | usable `user_name` configured | the principal is `user_name`; deletes. A different `user` is refused with `user_mismatch` |
| stdio (`MODE_STDIO`) | `user_name` missing, empty or blank | refused with `principal_required`; nothing is deleted |
| legacy TCP/SSE app (`MODE_LEGACY`) | no principal | deletes by ID only; `user` is not passed on; logs `delete_knowledge.unauthenticated-legacy` |
| principal socket (`MODE_PRINCIPAL`) | no principal | refused with `principal_required`; nothing is deleted |
| principal socket (`MODE_PRINCIPAL`) | principal | deletes. A different `user` is refused with `user_mismatch` |

When a delete is allowed, the creator of the entry does not limit it: any allowed caller may delete any shared entry. There is no `enforce_principal` setting. While the legacy TCP/SSE app is served, enabling the principal socket does not stop principal-less deletion: a process on the same host can still delete through the legacy app. It stops only when Phase 2b removes the legacy mode (completion condition in T-prismind-session-user-from-authenticated-principal msg-864). The deployed unit (`deploy/spirrow-prismind.service`) starts the SSE app with `--host 127.0.0.1`, so there the legacy path is reachable only from processes on the Prismind host.

### Progress Management
| Tool | Description |
|------|-------------|
| `get_progress` | Get project progress with phases and tasks |
| `add_task` | Add a new task to progress sheet |
| `get_task` | Get single task details by ID |
| `update_task` | Update task (name, description, status, priority, phase move) |
| `delete_task` | Delete task with blocked_by reference cleanup |
| `update_task_status` | Update task status |
| `start_task` | Mark task as in_progress |
| `complete_task` | Mark task as completed |
| `block_task` | Mark task as blocked |

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│                       MCP Server                             │
│  ┌────────────────────────────────────────────────────────┐  │
│  │                        Tools                           │  │
│  │  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐      │  │
│  │  │ Session │ │ Project │ │Document │ │Knowledge│ ...  │  │
│  │  └────┬────┘ └────┬────┘ └────┬────┘ └────┬────┘      │  │
│  └───────┼──────────┼──────────┼──────────┼─────────────┘  │
│          │          │          │          │                 │
│  ┌───────┴──────────┴──────────┴──────────┴─────────────┐  │
│  │                    Integrations                       │  │
│  │  ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐         │  │
│  │  │  RAG   │ │ Memory │ │  Docs  │ │ Drive  │         │  │
│  │  │ Client │ │ Client │ │ Client │ │ Client │         │  │
│  │  └────┬───┘ └────┬───┘ └────┬───┘ └────┬───┘         │  │
│  └───────┼──────────┼──────────┼──────────┼─────────────┘  │
└──────────┼──────────┼──────────┼──────────┼────────────────┘
           │          │          │          │
           ▼          ▼          ▼          ▼
      ┌────────┐ ┌────────┐ ┌────────────────────┐
      │ChromaDB│ │ Memory │ │    Google APIs     │
      │  RAG   │ │ Server │ │ Docs/Drive/Sheets  │
      └────────┘ └────────┘ └────────────────────┘
```

## Development

### Setup

```bash
# Install with dev dependencies
pip install -e ".[dev]"
```

### Testing

```bash
pytest
```

### Code Quality

```bash
# Format code
ruff format .

# Lint and fix
ruff check --fix .
```

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add some amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Related Projects

- [Model Context Protocol](https://modelcontextprotocol.io) - The protocol specification
- [MCP Servers](https://github.com/modelcontextprotocol/servers) - Official MCP server implementations
