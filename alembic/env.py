from logging.config import fileConfig

from sqlalchemy import create_engine, pool

from alembic import context
from paysplit_api.audit.models import AuditEvent
from paysplit_api.config import get_settings
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.kyc.models import KycVerification
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.notifications.models import Notification, NotificationPreference
from paysplit_api.salary.models import SalaryAccount
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.models import BeneficiaryTransfer

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = KycVerification.metadata
if any(
    model.metadata is not target_metadata
    for model in (
        SalaryAccount,
        Wallet,
        Beneficiary,
        SplitRule,
        LedgerAccount,
        LedgerEntry,
        LedgerTransaction,
        SplitExecution,
        SplitExecutionItem,
        BeneficiaryTransfer,
        AuditEvent,
        Notification,
        NotificationPreference,
    )
):
    raise RuntimeError("All database models must use the shared Base metadata")
database_url = str(get_settings().database_url)


def run_migrations_offline() -> None:
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(database_url, poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
