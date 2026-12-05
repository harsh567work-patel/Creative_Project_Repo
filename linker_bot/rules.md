# Project rules
Read @docs/architecture.md before planning any slice.
Stack: Python 3.11+, discord.py, FastAPI, PostgreSQL 15+, Procrastinate,
SQLAlchemy, Alembic.
Build one vertical slice at a time. Slices call each other only through api.py.
Write tests with fake Google and Discord clients. Run them before saying done.
Never read, print or commit secrets. Never log tokens, event titles or note text.
Every background job must be safe to run twice.
Ask before adding a dependency or changing another slice's tables.