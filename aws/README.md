# Undo Vault: locked backups in AWS

Your computer adds backups to an S3 bucket that locks each one for 7 days. Once a day, AWS restores the newest backup of
each database and emails you if any is broken or more than 26 hours old.

> **Don't sign in to AWS as an administrator on the command line of the computer your AI agent uses.** The agent could
> use that login to weaken the vault. Do the setup on the AWS website.

> **AWS Free plan:** it ends after 6 months or when your credits run out. AWS then suspends the account and later
> erases it, locked backups included. Upgrade to the Paid plan before relying on this for real data.

## 1. Prepare the account

1. Create an AWS account and turn on MFA (two-step sign-in). If you signed up with an AWS Builder ID, do this at
   [settings.aws.com](https://settings.aws.com) → **Manage security and sign-in → Security → Register device**. You don't
   need to activate "advanced features": that can't be undone, needs the Paid plan and removes AWS's spend limit.
2. In **Billing → Budgets**, create a $1 monthly budget with an email alert. It warns you but doesn't stop spending.

## 2. Create the vault

1. Choose a region near you, top right, and stay in it.
2. Open **CloudFormation → Create stack → With new resources**. Upload `vault.yaml`.
3. Name it `undo-vault`, enter your email, and keep `LockMode` as `GOVERNANCE`.
4. Tick the box about creating IAM resources and submit.
5. When it says `CREATE_COMPLETE`, open **Outputs** and note the bucket and user names.
6. Click the confirmation link AWS emails you. Without this you get no alerts.

## 3. Give this computer its limited key

1. Open **IAM → Users →** the user from Outputs **→ Security credentials → Create access key**.
2. Put the key in the file below yourself. Never paste it into an AI chat.

```powershell
$f = "$env:USERPROFILE\.aws\credentials"; if (-not (Test-Path $f)) { New-Item -ItemType File -Force $f | Out-Null }; notepad $f
```

```ini
[undo-vault]
aws_access_key_id = YOUR_KEY_ID
aws_secret_access_key = YOUR_SECRET
region = YOUR_REGION
```

3. Save the bucket name, then restart your terminal and AI app:

```powershell
[Environment]::SetEnvironmentVariable("UNDO_VAULT_BUCKET", "YOUR_BUCKET", "User")
```

## 4. Check it

From the project folder, confirm the key can only add backups:

```powershell
uv run python aws/check_key.py
```

Back up every database you set up with `undo-mcp add`:

```powershell
uv run undo-mcp backup
```

Then open **CodeBuild →** the project from Outputs **→ Start build**. Its log should end with a line like
`OK shop: restored 4 tables` for each database.

From now on, Undo refuses to apply a change unless its backup is locked in the vault first.

## 5. Back up every day

From the project folder, schedule a backup of every database for 1 pm. It catches up later if the computer was off, and also runs on battery:

```powershell
$action = New-ScheduledTaskAction -Execute "$PWD\.venv\Scripts\python.exe" -Argument "-m undo.backup" -WorkingDirectory "$PWD"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask "Undo backup" -Action $action -Settings $settings -Trigger (New-ScheduledTaskTrigger -Daily -At 1pm)
```

Run it once with `Start-ScheduledTask "Undo backup"`. A few seconds later, `Get-ScheduledTaskInfo "Undo backup"` should show
`LastTaskResult : 0`. Docker must be running, so set Docker Desktop to start when you sign in.

To stop daily backups, run `Unregister-ScheduledTask "Undo backup"`.

If the computer is off all day, you get an alert email. That is intended.

## 6. Turn on the real lock

When everything works, open **CloudFormation → undo-vault → Update**, keep the template, and change `LockMode` to
`COMPLIANCE`. New backups then can't be deleted by anyone, including you, until their lock ends.

## Update an older vault

Vaults made before backups were stored per database need the new template. First run `uv run undo-mcp backup`. Then open
**CloudFormation → undo-vault → Update**, replace the template with the new `vault.yaml`, and keep all the settings.

## Recover

1. On the AWS website, open the bucket, then `backups` and the database's folder, and turn on **Show versions**. If the newest backup looks wrong, use an older one.
2. Download it, then restore the file as shown in [Get data back](../README.md#get-data-back).

## Limits

- An agent can stop new backups or add junk ones. It can't remove locked ones, and the daily test should alert you.
- The daily test proves that a backup restores and has tables, not that its data is right.
- If the daily test itself never starts, there is no alert. Look at CodeBuild now and then.
- A database with no new backup for 7 days is treated as removed and stops causing alerts.
- Deleting the CloudFormation stack keeps the bucket and its backups.
