---
name: handover
description: Write this project's handover to the handover folder outside the repository and print a paste-ready restart note. Use when the user types /handover or asks to restart, clear the session, or hand work over.
---

# Handover (project override)

This project keeps its handover outside the repository, so the file is never committed or scanned with the code.

## Where it goes

Write the handover to `~/Desktop/Sniper-Office-handover/HANDOVER.md`. Replace the previous file there. Never write `HANDOVER.md` in the repository root.

## Steps

1. Collect the facts from the session and the repository: `git status --short`, `git log --oneline -5`, and any background process you started, with its port and how to stop it.
2. Write the handover with these sections, in order: **State**, **Done this session**, **Not done / not verified**, **Decisions waiting on the user**, **Next step**, **How to run and check**, **Tools available**.
3. Keep secrets out. Refer to them by name and location only.
4. Do not commit or push unless the user asks.
5. As the last fenced block of the reply, print a restart note the user can paste into a new session.
