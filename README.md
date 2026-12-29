# Undo

A safety net for AI agents that change real databases. Undo is an MCP server that:

1. **Rehearses** a change on a temporary copy and reports what it would really do.
2. **Asks you** to approve it on a web page outside the chat.
3. **Applies** it only if the live result matches the rehearsal exactly. Otherwise it cancels everything.

Works with Postgres databases up to 1 GB.

## Does it work?

I tested it by causing the disaster on purpose, using the demo shop.

1. **Asked an AI to delete inactive users.** The rehearsal showed that 250 users would also take 750 orders and 750 payments
   with them. Nothing changed until I approved it in the browser.
2. **Tried to delete the locked AWS backup as an administrator.** AWS refused:

   ![AWS refusing to permanently delete a locked backup](docs/locked-backup.png)

3. **Wiped the database and every local backup**, then recovered from AWS. All 5,300 rows matched the originals exactly.
   Restoring the downloaded backup took 5 seconds.

Steps 2 and 3 use the optional [AWS vault](aws/README.md).

## Install

You need [Docker](https://www.docker.com/) (running), [uv](https://docs.astral.sh/uv/) and [Git](https://git-scm.com/).

**Claude Code:** put your database address in this command and run it:

```powershell
claude mcp add undo --scope user --env UNDO_DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE -- uvx --from git+https://github.com/awaisarif18/undo undo-mcp
```

**Cursor and most other apps:** add this to the app's MCP settings. VS Code uses `"servers"` instead of `"mcpServers"`.

```json
{
  "mcpServers": {
    "undo": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/awaisarif18/undo", "undo-mcp"],
      "env": { "UNDO_DATABASE_URL": "postgresql://USER:PASSWORD@HOST:5432/DATABASE" }
    }
  }
}
```

The address contains your password, so keep it out of Git. The first start and the first rehearsal are slower because they
download what they need. To update later, run `uvx --refresh --from git+https://github.com/awaisarif18/undo undo-mcp`, then
press Ctrl+C.

Tested on Windows. On Linux, a database on the same computer may need to accept connections from Docker.

## Try it with the demo shop

Try Undo here before using a real database:

```powershell
git clone https://github.com/awaisarif18/undo.git
```

```powershell
docker compose --project-directory undo up -d
```

The shop's address is `postgresql://postgres:demo@127.0.0.1:5433/shop`. Use it in the install command above. In VS Code, you can
instead open the `undo` folder and allow the `undo` tools: `.vscode/mcp.json` is already set up. That file holds only the demo
password. Never put a real one in it.

Start a new chat and ask: *"Clean up inactive users in my shop database."*

To reset the demo, run `docker compose down -v` in the `undo` folder, then start it again.

## Restore a backup

Each successful rehearsal saves a backup in `.undo/backups/<rehearsal ID>.dump` in your user folder. It has already been restored once, so
you know it works. Restore into a **new** database, never over the live one. For the demo shop:

```powershell
docker compose cp "$HOME/.undo/backups/REHEARSAL_ID.dump" shop:/tmp/backup.dump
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
