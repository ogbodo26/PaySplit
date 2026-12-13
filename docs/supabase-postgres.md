# Supabase PostgreSQL

PaySplit uses standard PostgreSQL through SQLAlchemy and Alembic; it does not
require Supabase Auth or Supabase-specific database APIs. A Supabase project can
host the database independently from the API.

## Configure the connection

1. Create a Supabase project and keep its database password private.
2. In the Supabase Dashboard, open **Connect** and choose a connection string
   supported by the machine or hosting platform running PaySplit. Use a direct
   connection when supported; otherwise use the session pooler. Check the
   provider's current guidance if you intend to use a different pooler mode.
3. Set `DATABASE_URL` in the ignored local `.env` file or in your deployment
   platform's secret settings. Keep the Supabase host, port, username, and
   database name from the provided URI. Use the `postgresql+psycopg://` scheme
   and require SSL with `sslmode=require`. If the URI already has query
   parameters, append `sslmode=require` with `&` instead of `?`.
4. URL-encode special characters in the password before placing it in the URI.
   Never commit the URI or paste database credentials into source code.

The local `.env.example` keeps the local Docker database as its default and
includes a commented Supabase URI format. Do not replace your local `.env`
without saving its current local database URL if you still need local
development.

## Render deployment

The API does not create database tables when it starts. The GitHub Actions
deployment workflow applies pending migrations before triggering Render. Add
the Supabase connection URI as the GitHub repository secret
`SUPABASE_DATABASE_URL`; use the `postgresql+psycopg://` scheme, SSL, and a
connection mode suitable for migrations (the session pooler is suitable). This
secret should point to the same Supabase project as the Render service's
`DATABASE_URL`.

The workflow runs `alembic upgrade head`, which applies migrations not yet
recorded by Alembic. On a new, empty database this creates the schema defined
by the repository's migrations. It does not repair tables that were manually
dropped after their migrations were recorded.

The deployment waits for migrations to succeed before triggering Render. Check
the GitHub Actions run for migration errors and Render's service settings to
confirm `DATABASE_URL` targets the same project. In Supabase, open **Table
Editor** and select the `public` schema, or run the verification query below in
**SQL Editor**.

## Apply the schema to a new Supabase database

This procedure applies the existing PaySplit schema only; it does not copy
records from the local database.

1. Set `DATABASE_URL` to the Supabase project URI in the environment where you
   run Alembic. Verify the target project in the Supabase Dashboard before
   continuing. Alembic changes the database selected by this setting.
2. Apply the repository's migrations:

   ```sh
   alembic upgrade head
   ```

3. Check the current migration revision:

   ```sh
   alembic current
   ```

4. In the Supabase SQL Editor, verify that PaySplit's tables exist:

   ```sql
   SELECT table_name
   FROM information_schema.tables
   WHERE table_schema = 'public'
   ORDER BY table_name;
   ```

Future schema changes should be made in the application models and Alembic
migrations, then reviewed and applied with `alembic upgrade head`. Use the
Supabase Table Editor or SQL Editor to inspect data, but avoid making untracked
schema changes there.

For production, also configure the other required application settings, restrict
database network access to the application where possible, and enable the
backups and recovery options appropriate for the selected Supabase plan.
