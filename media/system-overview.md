# Briefing Document: bulletproof-process-knowledge-mcp 1.0.9

This document describes bulletproof-process-knowledge-mcp 1.0.9, released 2026-12-19, public at github.com/BulletproofSoftwareAI/bulletproof-process-knowledge-mcp, open for anyone to install.

## What it is

An MCP server that gives AI agents your rules and procedures. The agent asks in plain words and gets the matching records, so you do not have to put all rules into every prompt.

## How it works

1. You write the knowledge as YAML files.
2. `ingest.py` loads it into the vector database Qdrant.
3. The server offers three tools to the agent. It only reads.

The search works by meaning. It uses a small embedding model, all-MiniLM-L6-v2, that runs on your computer.

## The three tools

| Tool | What it does |
|---|---|
| `process_query` | Finds records by meaning |
| `process_lookup` | Gets one record by its exact id |
| `process_validate` | Checks a new record: are all required fields there, and is there already a similar one? |

## Four kinds of knowledge

- `rule`: a condition and what to do
- `sop`: a procedure in steps
- `edge_case`: a special situation and what to do
- `decision_tree`: questions that lead to a decision

The file `_schema.yaml` says which fields each kind needs.

## What is new since 1.0.6

- 1.0.7: a Docker Compose file with its own Qdrant.
- 1.0.8: release images are scanned, signed and published.
- 1.0.9: one library updated.

The three tools work as before.

## Install

```
git clone https://github.com/BulletproofSoftwareAI/bulletproof-process-knowledge-mcp.git
cd bulletproof-process-knowledge-mcp
docker compose up -d qdrant
docker compose run --rm ingest
docker compose run --rm -T server
```

The last command is what an MCP client runs. It uses standard input and output and opens no port.

## Known limits

- It knows only what you load. The examples are a start, not a rule book.
- Loading and searching must use the same embedding model.
- The Docker image contains the model. Without Docker, it is downloaded on first use (about 90 MB).
- A similar record is only reported; you decide what to do.
