# Portfolio Tracker (MVP skeleton)

Cross-broker portfolio tracking - aggregates positions from Trading212 and XTB
(imports of their exports) into one dashboard, with a Czech tax report. (XTB
switched its API off on 14 March 2025, so XTB data comes from the xStation
export.)

## Running locally

```bash
./start.sh            # or: sudo ./start.sh
```

Starts the backend (http://localhost:8000/docs) and the frontend
(http://localhost:3000), and seeds a test user + T212 account. Needs `uv` and
`npm` - **no database server and no Docker**: the data is one SQLite file,
`backend/data/portfolio.db`. Back it up by copying it while the app is
stopped (or with `sqlite3 backend/data/portfolio.db ".backup backup.db"`).
`backend/seed_data.sh` then loads sample data.

Coming from the Postgres version of `start.sh`? Delete the `DATABASE_URL`
line from `backend/.env` and upload your CSV exports again - nothing gets
duplicated.

## Running on a server

`deploy/` runs the app on one small server - Oracle Cloud Always Free, an old laptop
or a Raspberry Pi - with Docker, reachable only through Tailscale, deployed from
GitHub Actions on every merge to `main`, with nightly backups. Step-by-step guide
(in Czech): [deploy/README.md](deploy/README.md).

## Backend (FastAPI)

```bash
cd backend
uv sync
uv run uvicorn app.main:app --reload
```

The database is SQLite by default (`backend/data/portfolio.db`, created on
first start). Any other database SQLAlchemy supports works through
`DATABASE_URL` (environment variable or `backend/.env`), e.g. Postgres for
several users:

```
DATABASE_URL=postgresql://user:password@localhost:5432/portfolio_tracker
```

API will be live at `http://localhost:8000`. Interactive docs at
`http://localhost:8000/docs` (FastAPI generates these automatically -
very useful for testing the upload endpoint without a frontend).

Tests (`uv run pytest`) use a throw-away SQLite file; set
`TEST_DATABASE_URL` to run them against Postgres (see
`backend/tests/conftest.py`). CI runs both.

### Testing the T212 CSV upload without a frontend

1. `POST /portfolio/accounts` with `{"broker": "T212", "display_name": "test"}`
   (in the `/docs` UI), note the `id` it returns.
2. `POST /portfolio/upload/t212?broker_account_id=<id>` with your T212
   CSV export as the `file` field.
3. `GET /portfolio` to see the aggregated positions.

## Frontend (Next.js)

```bash
cd frontend
npm install
npm run dev
```

Runs at `http://localhost:3000`. Expects the backend at
`http://localhost:8000` by default (override with `NEXT_PUBLIC_API_URL`
in a `.env.local` file if needed). Pages rendered on the server use
`API_INTERNAL_URL` first when it is set (in Docker the browser calls `/api`,
the Next.js server calls `http://backend:8000`).

## What's here vs. what's still missing

Included:
- T212 CSV import: several files at once, duplicates skipped, fees and the
  broker's exchange rate kept, rows the app can't account for reported
- XTB import of the xStation export (the Cash Operations sheet of the XLSX
  report, old and 2026 layout, or a CSV; any platform language): trades from
  the comments, XTB's conversion kept as the broker rate, price currency from
  the exchange suffix or CNB rates; the same share at XTB and T212 counts as
  one security
- Broker accounts in the UI: add (each XTB currency account is one), rename,
  clear the imported trades, delete; last import per account; download of the
  whole database as a backup
- Positions, open lots (FIFO/LIFO) and a holding-period table (time test)
- Czech tax report: FIFO across accounts, CNB daily rate / GFŘ unified rate /
  the broker's rate, export for the tax return
- Dashboard: positions, cost basis per currency and in CZK (CNB rate), broker
  filter; a value chart that still uses *simulated* prices
- Deployment to a small server with CI deploys and backups (`deploy/`)

Not yet built (next steps, roughly in priority order):
1. Real market prices (the value chart is a simulation until then) - needs a
   data source: free keyless ones are gone or unofficial (Stooq wants an API key
   since 2026), so this is a choice of provider (and maybe an API key)
2. Dividends for the tax return (foreign dividends + tax withheld, per country)
3. Alembic migrations: `create_all` adds new tables but never new columns, so a
   model change needs a migration once there is data on the server
4. Auth (not needed while the app is only reachable through Tailscale)
5. IBKR integration
