# Undo

A safety net for AI agents that change real databases. Undo is an MCP server that:

1. **Rehearses** a change on a temporary copy and reports what it would really do.
2. **Asks you** to approve it on a web page outside the chat.
3. **Applies** it only if the live result matches the rehearsal exactly. Otherwise it cancels everything.

Works with Postgres databases up to 1 GB.

## Try it with the demo shop

You need Docker (running) and [uv](https://docs.astral.sh/uv/).

```powershell
docker compose up -d
```

```powershell
claude mcp add undo --scope user --env UNDO_DATABASE_URL=postgresql://postgres:demo@127.0.0.1:5433/shop -- uv run --directory "C:\path\to\undo" python -m undo.server
```

**VS Code with GitHub Copilot** needs no command: open this folder and VS Code reads `.vscode/mcp.json`. Allow the `undo`
tools when it asks. That file holds only the demo password. Never put a real one in it.

Start a new chat and ask: *"Clean up inactive users in my shop database."*

To reset the demo, run `docker compose down -v`, then start it again.

## Restore a backup

Each successful rehearsal saves a backup in `.undo/backups/<rehearsal ID>.dump`. It has already been restored once, so
you know it works. Restore into a **new** database, never over the live one. For the demo shop:

```powershell
docker compose cp .undo/backups/REHEARSAL_ID.dump shop:/tmp/backup.dump
```

```powershell
docker compose exec shop createdb -U postgres recovered
```

```powershell
docker compose exec shop pg_restore -U postgres --no-owner -d recovered /tmp/backup.dump
```

Backups contain your real data and are never deleted automatically. Remove old ones yourself.

## Locked backups in AWS (optional)

Backups on your computer can be deleted along with everything else. The [Undo Vault](aws/README.md) keeps copies in AWS
that this computer can't delete, and tests one every day.

## Tests

```powershell
uv run pytest
```

## Limits

- **Approval on the same computer isn't a hard wall.** An agent that can run commands runs as you, so it could find the
  database password and skip Undo. This version protects against mistakes, not a determined agent.
- Without the AWS vault, backups are ordinary files that can be deleted. Permissions (`GRANT`) aren't included in them.
- Matching compares row counts and structure, not every row. On a busy table, changes may be cancelled often.
- Undo can't see changes to permissions. If that is all the SQL does, the report says it saw no effect.
- Reports hide text but show numbers, so numeric private data (such as salaries) reaches the AI.
- Databases using extensions missing from the standard Postgres image can't be rehearsed.
- Sequence numbers and outside effects, such as emails, can't be undone.
- Restarting your AI app cancels pending approvals. Rehearse again.

## License

[MIT](LICENSE)
