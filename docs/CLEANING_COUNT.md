# Counting what the cleaning would take out

Before training data is stored, Foundry takes passwords, keys and mail addresses out of it
([TRAINING_DATA.md](TRAINING_DATA.md)). This command counts, in what is already stored, what the
cleaning would take out. It reads and counts. It changes, copies and sends nothing, and it
never shows a value, a part of one or its length.

## Start it

On the router, in the folder with its `docker-compose.yml`:

```bash
docker compose exec foundry-router python -m foundry_training.cleaning_count --router
```

Started another way (a NAS, for example), the container may have another name: `docker ps` shows it,
then `docker exec -it NAME python -m foundry_training.cleaning_count --router`.

On the PC, in the folder Foundry runs from:

```powershell
py -3 -m foundry_training.cleaning_count --pc
```

On a workstation that the installer set up, in `<folder>/app`, with the Python of that folder:

```powershell
..\venv\Scripts\python.exe -m foundry_training.cleaning_count --pc
```

```bash
runuser -l foundry -c 'cd /srv/foundry/app && /srv/foundry/venv/bin/python -m foundry_training.cleaning_count --pc'
```

It takes the folder with Foundry's state from `FOUNDRY_COORD_STATE` or from the client's settings.

It first says roughly how long it takes, then a line every 30 seconds. Ctrl+C stops it; the same
command goes on where it was.

| Option | What it does |
|---|---|
| `--unlock` | Router: asks for the passphrase of the secret store, so that those secrets are compared as well. It is not shown and not kept. With a wrong one it stops at once. What an earlier run counted without those secrets is counted again. |
| `--folder PATH` | Counts one more folder, for example the training archive on a share. May be given more than once. |
| `--only TEXT` | Only places with this text in their name. |
| `--pace N` | How long it waits after each piece, in times of what the piece took. 1 is the default, 0.2 is quick, 5 is very gentle. |
| `--again` | Starts from the beginning. |
| `--state FILE` | Another place for the progress file. |

## Read the result

1. **Known by value, and found.** The secrets Foundry knows itself (settings, environment, client
   keys, the secret store when unlocked), by name, and where each was found. Change these first: a
   changed key makes every stored copy worthless. Only what was compared counts: the last line names
   the secrets that were, and a line **NOT COMPARED** names what was not, and why (the secret store
   is locked, for example). It also says when the list of secrets has changed since the
   count, and `--again` compares those of now. The line **THE TRAINING ARCHIVE'S COPY** says whether
   the archive was counted as well or not looked at.
2. **Found, by place and kind.** A place is a table of a database, or the files of one kind in a
   folder. For each kind: how many pieces, how many different ones (likely real / likely made up),
   the oldest and the newest date. The same text can stand in many records, so look at the
   different ones first. The kind **beside-a-mark** is a word that stands right behind a mark
   of an earlier cleaning, without the name of a field, and may be a value. The cleaning takes
   it out only on the line of the mark, and only when no person would write such a word (a path,
   a file, the number of a commit and a UUID stay); the count names all of them.
3. **Not read.** What it could not look into and why: pieces in a form it does not know, encrypted backups, packed databases, an
   archive on a share, secrets it could not compare. Files that hold secrets on purpose (the
   settings, the secret store) are named there and not counted.

"Likely made up" means test keys, examples, placeholders and pieces of code. It is a guess from the
form of the value, both ways: a password that is a plain word counts as made up.

After an interruption the different ones are known for each part only, so it says "3 to 7": at
least 3, at most 7. The dates of message texts come from the records that point to them, and are
known only when both were read in one go. A place counted by an earlier run with fewer secrets or
another cleaning says so, and is counted again at the next start.

## What it does to the machine

Databases are opened read-only, in short reads with nothing held in between, so the router can go
on writing and can empty its log. It runs at the lowest priority and waits after every piece, longer
when the machine is busy. The only file it writes is its progress file, `cleaning-count.json` in the
data folder: numbers, names of places, the row it reached, and one hash of two bytes over the whole list
of what was compared, which tells it that the list is another one by now. Delete it when you are done. Rows
added after the start of a place are not counted. Beside a database that nobody has open, SQLite may
leave its own small `-shm` and `-wal` files; the program that opens the database next removes them.
