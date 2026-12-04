# Smart Backup and Disaster Recovery System

A Python command-line tool for Linux that creates versioned backups using rsync hard-linked snapshots, verifies files with SHA-256, stores history in SQLite, and schedules backups with Cron.

**Author:** Devanshi Shishirbhai Mandalia (26MCC010)
**Course:** System Administration, M.Tech CSE (Cyber Security), Nirma University

## Features

- Space-efficient snapshots (`rsync --link-dest`)
- SHA-256 integrity checking and change detection
- Backup history and logs in SQLite
- Restore a single file or a full snapshot, with checksum verification
- Retention policy (`--keep N`)
- Automatic scheduling with Cron

## Requirements

Linux, Python 3.8+, rsync, cron

## Installation

```bash
sudo apt install rsync python3 cron
git clone https://github.com/<your-username>/smartbackup-project.git
cd smartbackup-project
chmod +x smartbackup.py
```

## Usage

```bash
./smartbackup.py backup --source ~/testdata --dest ~/backups --keep 7
./smartbackup.py list
./smartbackup.py history --file notes/todo.txt
./smartbackup.py verify --id 1
./smartbackup.py restore --id 1 --file a.txt --target ~/restored
./smartbackup.py logs
./smartbackup.py schedule --source ~/testdata --dest ~/backups --cron "0 2 * * *"
```

## Limitations

Command-line only, no encryption, no remote/cloud backup, destination must support hard links (e.g. ext4).
