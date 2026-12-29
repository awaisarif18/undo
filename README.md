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

**1. Set up your database.** Pick a short name, such as `shop`:

```powershell
uvx --from git+https://github.com/awaisarif18/undo undo-mcp add shop
```

It asks for the database address and a passphrase. Undo encrypts the address with that passphrase, and uses a separate
read-only login for rehearsals and backups. **The passphrase can't be recovered.** If you forget it, run `add` again.

**2. Connect your AI app.** There are no passwords in this step. For Claude Code:

```powershell
claude mcp add undo --scope user -- uvx --from git+https://github.com/awaisarif18/undo undo-mcp
```

For Cursor and most other apps, add this to the MCP settings. VS Code uses `"servers"` instead of `"mcpServers"`.

```json
{
  "mcpServers": {
    "undo": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/awaisarif18/undo", "undo-mcp"]
    }
  }
}
```

The first start and the first rehearsal are slower because they download what they need. To update later, run
`uvx --refresh --from git+https://github.com/awaisarif18/undo undo-mcp --help`.

Tested on Windows. On Linux, a database on the same computer may need to accept connections from Docker.

**Don't give your AI the powerful database password anywhere else.** If it needs to look at data, give it a read-only login.

## Try it with the demo shop

Try Undo here before using a real database:

```powershell
git clone https://github.com/awaisarif18/undo.git
```

```powershell
docker compose --project-directory undo up -d
```

The shop's address is `postgresql://postgres:demo@127.0.0.1:5433/shop`. Use it when `undo-mcp add` asks.

For a quick look without a passphrase, open the `undo` folder in VS Code and allow the `undo` tools. `.vscode/mcp.json` is
already set up using `UNDO_DATABASE_URL`. That is only for the demo: never put a real password in it.

Start a new chat and ask: *"Clean up inactive users in my shop database."*

To reset the demo, run `docker compose down -v` in the `undo` folder, then start it again.

## Get data back

Each successful rehearsal saves a backup that has already been restored once, so you know it works. Ask your AI:

- *"Put back the users we just deleted."* It rehearses adding the missing rows, keeps newer data, and asks you to approve.
- *"Recover the whole backup."* After you approve, it goes into a **new** database. The live one isn't touched.

Putting rows back needs tables with a primary key, handles up to 100,000 rows, and doesn't reverse edits to rows that still
exist or bring back a dropped table. For those, recover the whole backup and copy what you need.

To restore a backup file yourself, for example one downloaded from AWS:

```powershell
uvx --from git+https://github.com/awaisarif18/undo undo-mcp recover backup.dump --database shop
```

Only restore files you made. A backup file can run its own SQL.

## See what happened

```powershell
uvx --from git+https://github.com/awaisarif18/undo undo-mcp dashboard
```

This opens a page with your databases, backups and history. Everything is kept in the `.undo` folder in your user folder.
Backups contain your real data and are never deleted automatically, so remove old ones yourself.

## Settings

Edit `.undo/databases.json` to add these to a database:

```json
"tolerance_percent": 0,
"warnings": [
  {
    "message": "Recent customers affected",
    "table": "public.users",
    "where": "id IN (SELECT user_id FROM orders WHERE created_at > now() - interval '30 days')"
  }
]
```

- **`warnings`** mark a change as high risk if it edits or deletes matching rows. The table needs a primary key.
- **`tolerance_percent`** lets row counts differ slightly from the rehearsal, for busy databases. 0 means an exact match.

## Locked backups in AWS (optional)

Backups on your computer can be deleted along with everything else. The [Undo Vault](aws/README.md) keeps copies in AWS
that this computer can't delete, and tests one every day.

## Tests

```powershell
uv run pytest
```

## Limits

- **The passphrase stops an AI from finding the powerful password.** An AI that can run commands as you could still tamper with
  Undo, imitate its approval page, or read data with the read-only login. Only a separate computer or user account prevents
  that.
- With `UNDO_DATABASE_URL` there is no passphrase, and the password is in plain text. Use it only for the demo.
- Without the AWS vault, backups are ordinary files that can be deleted. Permissions (`GRANT`) aren't included in them.
- Matching compares row counts and structure, not every row.
- Undo can't see changes to permissions. If that is all the SQL does, the report says it saw no effect.
- Reports hide text but show numbers, so numeric private data (such as salaries) reaches the AI.
- History hides quoted text in SQL, but keeps the AI's reason as written. Anyone using your account can edit it.
- Rehearsal copies can't reach the internet. On Linux, they may still reach services on the same computer.
- Databases using extensions missing from the standard Postgres image can't be rehearsed.
- Sequence numbers and outside effects, such as emails, can't be undone.
- Restarting your AI app cancels pending approvals. Rehearse again.

## License

[MIT](LICENSE)
