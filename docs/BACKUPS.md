# Nightly backups (v0.181.434)

Logs → Data, card **Nightly backups**. The router makes an encrypted backup of itself every night and brings it to a folder or a share on another machine. **Off as delivered, and no target is set.**

## What is in it, and what is not

| In it | Not in it |
| --- | --- |
| all databases in the router's data folder (personas, clients, machines, settings, history, the history file) | the `.env` file beside the compose file, with the keys that stand in it |
| config.yaml and the provider keys typed on the page | the sign-ins of the Claude connections (sign in again) |
| the secret store, still locked with its own passphrase | media files and training data |
| the HTTPS certificate | of a PC: its project folders, logs, ssh key and the coordinator's stored evidence files (`evidence_blobs`: what each check printed) |
| the coordinator's database of each PC (can be switched off) | |

A coordinator that comes back without its evidence files keeps its state, queue and results. A check whose stored output is needed again runs again.

## Switch it on

1. Choose the folder or the share and press **Save**. A folder is named as the router's container sees it, so it must be mounted into it.
2. For a share: its password, **Store it**. It goes to this one server only. When you change the address it is removed and asked for again.
3. Both buttons save what stands above first. **Try it** writes a small file, reads it back and removes it. **Use this target** makes the router's own folder there. Without that step nothing is written: when a disk is not mounted, its empty folder would take the backup.
4. The backup password, twice. **Write it on paper before you type it the second time.**
5. Tick **A backup every night**. The first one starts within a minute.
6. When it is there, type what stands on your paper at **Check my paper**. It is tried on the newest file on the target and kept nowhere.

On the paper, both:

1. the backup password
2. the passphrase of the secret store

Note beside them: the address and the user of the target, and that the keys in `.env` are not in the backup.

The router keeps the password in the secret store, so it can work at night, but when the router is gone only the paper opens the files. Nobody can recover it. Changed on Access → Secrets, the password is treated as on the card: the earlier one is kept for the files it opens, and the paper is asked for again.

The secret store must be unlocked. After a restart of the router it is locked, and the backups wait until you unlock it (Access → Secrets).

## What happens each night

- The databases are copied while the router works on, each as it was at one moment. Empty pages are neither read nor written: a file of 19 GB with 17 GB of them costs about 2 GB. The copy is compared with the original (tables, indexes, triggers, rows) before it is packed. If it is not the same, the file is copied whole.
- The copy goes to the disk in small pieces with a rest after each, so the router's own writes do not wait behind it.
- The file is written under a temporary name, read back, compared and only then given its name. No file is ever replaced.
- After a good one, older ones go: 7 days, 4 weeks and 6 months are kept (each can be changed), and never fewer than the newest three. Only files of this router are removed, and only ones it can open.
- If the target is away or full, nothing stops and nothing older is removed. When it goes away while a file is sent, the finished file stays on the router and is sent first when the target is back. When it is away from the start, no file is made that night; it is tried again each hour. When older ones are not cleaned because a question is open (a much smaller backup, a damaged database), the message about a full target names it.
- The router's own backup comes first, and each PC is taken by itself: whatever one PC sent, and whatever goes wrong with its files on the target, the others and the router are backed up.
- After a restore, the newest sound backup from before it and the one the router was restored from stay for good, whatever the numbers say. Remove them by hand when you do not need them.
- A PC that was forgotten (the button Forget) is not checked and not told about any more. Its files stay until you remove them.
- When a backup holds less than half of the largest one before it, it is stored, you are told, and **nothing older is removed until you press That is right** on the card.
- A PC is known by its key, so each PC needs a key of its own. What it sends is opened on the router first: it must be a whole coordinator's database. If it is not, it is named on the card, kept apart (one for each PC) and replaces nothing. A PC that stops while it sends is given up after two minutes and asked again.
- Every 30 days the newest file is fetched, opened in an empty folder, looked at and removed again. This comes before older ones are removed: when a file is no good, nothing of that router or PC goes. It uses the stored password, so it does not test your paper.

The router needs free room for it while it works. The card says how much. When there is too little, it does not start and says how much is missing; 1 GB always stays free for the router. When a database has many empty pages, it says so: give them back first, on Logs → Storage, The router's databases.

When the router takes secrets over HTTPS only (Access → Secrets), a PC's database must come over HTTPS too. When one is refused, the card and the alert say what to do: switch the HTTPS listener on (Access → Secrets), set the `url` under `[foundry]` in the PC's project file to that https address and `FOUNDRY_TLS_FINGERPRINT` to the fingerprint shown, and restart the coordinator. Or allow plain HTTP for secrets on that page.

## When you are told (class "storage", Monitor → Alerts & digest)

| What | When |
| --- | --- |
| the newest good backup of the router, or of a PC, is too old, for whatever reason | after 3 days (can be changed), again each week |
| the secret store is locked, or the router was restored and waits for your answer | a day after the night that was missed |
| a stored file can not be opened any more | at once |
| a backup is much smaller than the ones before, or what a PC sent is no good | at once, again each week |
| a database of the router or of a PC is damaged: the backup is made and marked all the same, and nothing older is removed until one is made from a sound database again | at once, again each week |
| your paper was never checked, or half a year ago | a day after the password was set, then each month |

A PC that is gone for good: press **Forget** beside its name. Its files stay.

## Bring it back

**On the same router:** **Restore from the target…**, choose one, **Bring it here**, type its password, **Restore this backup…**. The files of now go to `data/restore/previous`.

**On a new router:** copy the newest file from the target to your PC (`router-<id>/router/`, the highest number) and give it to the setup wizard, "Restore from a backup". Then unlock the secret store with its passphrase, set the keys in `.env` and sign in the Claude connections again.

After a restore the router makes no backups until you say which one it is: **This router takes over** (the other one is gone), or **The other one still runs**, which gives this one a folder of its own.

**A PC's coordinator:** open its file into a new folder, stop the Foundry Client, and put `pc/coordinator.sqlite` in the coordinator's state folder:

```
python -m foundry_router.backup unpack coordinator-000123-20270101-030000.fbak NEW-FOLDER
```

The command works for every backup file. It never writes into a folder that has something in it. It asks for the password.

A file made by this release can not be read by a router older than v0.181.434, which says that the format is not supported. Files from before can be read by all.

## Settings (`backups` in config.yaml, all on the card)

`enabled`, `target_type` (`folder` or `smb`), `target_dir`, `smb_server`, `smb_share`, `smb_path`, `smb_user`, `at_hour` (the router's clock), `keep_days`, `keep_weeks`, `keep_months`, `coordinator`, `check_days` (0 = never), `alert_days`. A lower number of kept backups counts only when it was saved on the page. The two passwords are in the secret store, group `router-only`, which no client key can read.

Setting it up and restoring is for the owner: an admin who signed in, or the admin key typed again. Chats can not do it.
