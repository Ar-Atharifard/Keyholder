# Keyholder

Keyholder is a backend for managing proxy subscriptions through Marzban.

[![CI](https://github.com/Ar-Atharifard/Keyholder/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Ar-Atharifard/Keyholder/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)

## What it does

- Give each customer a subscription URL that can survive account remapping and server upgrades.
- Fetch the customer's available connection profiles and render a subscription or usage page.
- Manage Marzban accounts and inbound selections through an authenticated admin API.
- Record purchases, payments, and referrals, with optional private receipt storage.

## Architecture

```mermaid
flowchart LR
    Operator[CLI or Telegram client] --> Dispatcher[Authorized dispatcher]
    Dispatcher --> Admin[Admin API]
    Admin --> Core[Keyholder]
    Core --> Marzban[Marzban API]
    Core --> DB[(PostgreSQL or SQLite)]
    Alembic[Alembic] --> DB
    Customer[Subscription client] --> Delivery[Subscription endpoint]
    Customer -.-> Worker[Optional Cloudflare Worker]
    Worker -.-> Delivery
    Delivery --> Core
```

The independently installed admin client reaches the private API through an
operator-configured dispatcher. Marzban manages proxy credentials, quota, expiry,
and selected inbounds. Keyholder stores customer identities, subscription mappings,
and the ledger. The optional Worker forwards subscription requests to Keyholder.

## Design notes

- [Stable URLs](docs/api.md#routes) depend on retaining the public base URL and
  stored identity. Remapping an upstream account preserves the customer's token.
- [Token recovery](docs/configuration.md) requires backing up the token encryption
  key with the database so existing URLs can still be retrieved after a restore.
- [Runtime configuration](docs/configuration.md) uses a single application worker
  with PostgreSQL or SQLite. The rate limiter is held in that worker's memory.
- [Billing](docs/billing.md) tracks purchases, payments, and gifts separately from
  the explicit operations that change a Marzban plan.
- [Administrative operations](docs/api.md#administrative-operation-protocol-v1)
  define the boundary between the backend and the separate admin client.
- [Contribution guidelines](CONTRIBUTING.md) require synthetic test data and keep
  credentials and customer records out of Git.

## Quick start

With Python 3.12+ and [uv](https://docs.astral.sh/uv/), run from a source checkout:

```sh
uv sync --frozen --extra dev
cp .env.example .env
mkdir -p data
```

Set `KEYHOLDER_ADMIN_KEY`, a valid Fernet `KEYHOLDER_TOKEN_ENCRYPTION_KEY`, and
Marzban connection settings in `.env`. See [configuration](docs/configuration.md).

```sh
uv run alembic upgrade head
uv run uvicorn keyholder.main:create_app --factory --host 127.0.0.1 --port 18000
```

`GET /health` checks database connectivity. Keep administrative endpoints on a
private interface. The Dockerfile and `docker-compose.yml` provide another way to
run the application locally.

## Quality

[GitHub Actions](docs/ci.md) runs three jobs:

| Job | Checks |
| --- | --- |
| Verify | Ruff lint and formatting, mypy, actionlint, Gitleaks, pytest, and SQLite migrations and schema checks |
| Worker | Node unit tests and a workerd runtime test with a synthetic upstream |
| Build | Python packages, source and OpenAPI exports, an isolated wheel check, and Docker image migration and import checks |

Default-branch runs make checked build artifacts available for download.

## Documentation

| Guide | Contents |
| --- | --- |
| [Configuration](docs/configuration.md) | Environment, credentials, and upgrades |
| [API](docs/api.md) | Authentication, account operations, and subscriptions |
| [Billing](docs/billing.md) | Ledger, referrals, receipts, and storage |
| [Development](docs/development.md) | Code layout and local checks |
| [CI and builds](docs/ci.md) | Build artifacts and verification |
| [Subscription Worker](integrations/cloudflare-subscription/README.md) | Optional request forwarding |

## Related repositories

- [Keyholder Admin](https://github.com/Ar-Atharifard/Keyholder-Admin) provides the CLI and Telegram client.
- [Keyholder Infra](https://github.com/Ar-Atharifard/Kyholder-Infra) contains Ansible and recovery tooling for operators.

## Development process

Developed with substantial direct assistance from OpenAI Codex. Human maintainers
review changes and remain responsible for releases and operation.
See [contributing](CONTRIBUTING.md) and [security reporting](SECURITY.md).

## License

[MIT](LICENSE). Marzban and other dependencies retain their own licenses. See
[upstream licensing](docs/development.md#upstream-licensing).
